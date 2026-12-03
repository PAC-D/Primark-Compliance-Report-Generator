import base64
from unittest.mock import patch

import httpx
import pytest

from tps import mailer

SECRET = "s3cr3t-value"
SEND_URL = "https://graph.microsoft.com/v1.0/users/primark@pac-d.com/sendMail"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("MS_TENANT_ID", "tenant-1")
    monkeypatch.setenv("MS_CLIENT_ID", "client-1")
    monkeypatch.setenv("MS_CLIENT_SECRET", SECRET)
    monkeypatch.setenv("MAIL_FROM", "primark@pac-d.com")
    monkeypatch.setattr(mailer, "_token", None)


def run(handler, sleeps=None, seen=None):
    """Call send_mail with a mocked transport; returns the recorded requests."""
    seen = [] if seen is None else seen

    def wrapped(request):
        seen.append(request)
        return handler(request)

    sleeps = [] if sleeps is None else sleeps
    with patch("tps.mailer._http", lambda: httpx.Client(transport=httpx.MockTransport(wrapped))), \
         patch("tps.mailer._sleep", sleeps.append):
        mailer.send_mail({"message": {}})
    return seen


def graph(send_responses, first_token=1):
    """Handler: token endpoint hands out tok-N, sendMail pops the given responses."""
    responses = list(send_responses)
    n = {"tok": first_token - 1}

    def handler(request):
        if "oauth2/v2.0/token" in request.url.path:
            n["tok"] += 1
            return httpx.Response(200, json={"access_token": f"tok-{n['tok']}", "expires_in": 3600})
        r = responses.pop(0)
        return r() if callable(r) else r

    return handler


def test_configured_needs_all_four_keys(monkeypatch):
    assert mailer.configured() is True
    monkeypatch.setenv("MS_CLIENT_SECRET", "")
    assert mailer.configured() is False


def test_message_shape():
    m = mailer.build_message(["a@x.com", "b@x.com"], "Subj", "<p>hi</p>",
                             [mailer.Attachment("r.pdf", "application/pdf", b"%PDF"),
                              mailer.Attachment("l.png", "image/png", b"\x89PNG", content_id="pacd-logo")])
    assert m["saveToSentItems"] is True
    assert m["message"]["subject"] == "Subj"
    assert m["message"]["body"] == {"contentType": "HTML", "content": "<p>hi</p>"}
    assert [r["emailAddress"]["address"] for r in m["message"]["toRecipients"]] == ["a@x.com", "b@x.com"]
    pdf, logo = m["message"]["attachments"]
    assert pdf["@odata.type"] == "#microsoft.graph.fileAttachment" and pdf["isInline"] is False
    assert base64.b64decode(pdf["contentBytes"]) == b"%PDF"
    assert logo["isInline"] is True and logo["contentId"] == "pacd-logo"
    assert mailer.request_size(m) > 0


def test_send_gets_token_then_posts_to_the_shared_mailbox():
    seen = run(graph([httpx.Response(202)]))
    tok, send = seen
    assert str(tok.url) == "https://login.microsoftonline.com/tenant-1/oauth2/v2.0/token"
    form = dict(x.split("=", 1) for x in tok.content.decode().split("&"))
    assert form["grant_type"] == "client_credentials"
    assert form["scope"] == "https%3A%2F%2Fgraph.microsoft.com%2F.default"
    assert form["client_id"] == "client-1" and form["client_secret"] == SECRET
    assert send.method == "POST" and str(send.url) == SEND_URL
    assert send.headers["Authorization"] == "Bearer tok-1"
    # a second send reuses the cached token: no token request
    seen = run(graph([httpx.Response(202)]))
    assert len(seen) == 1 and seen[0].headers["Authorization"] == "Bearer tok-1"


def test_401_with_cached_token_refreshes_once():
    run(graph([httpx.Response(202)]))  # primes the cache with tok-1
    seen = run(graph([httpx.Response(401), httpx.Response(202)], first_token=2))
    assert [r.url.path.endswith("token") for r in seen] == [False, True, False]
    assert seen[0].headers["Authorization"] == "Bearer tok-1"
    assert seen[2].headers["Authorization"] == "Bearer tok-2"


def test_403_raises_auth_error_with_admin_message():
    with pytest.raises(mailer.AuthError) as e:
        run(graph([httpx.Response(403)]))
    assert str(e.value).startswith("Email sending credentials expired or invalid (Microsoft Graph 403)")
    assert SECRET not in str(e.value)


def test_repeated_401_raises_auth_error():
    run(graph([httpx.Response(202)]))  # primes the cache
    seen = []
    with pytest.raises(mailer.AuthError, match="Graph 401"):
        run(graph([httpx.Response(401), httpx.Response(401)], first_token=2), seen=seen)
    assert [r.url.path.endswith("token") for r in seen] == [False, True, False]


def test_token_refused_raises_auth_error():
    with pytest.raises(mailer.AuthError) as e:
        run(lambda r: httpx.Response(401, json={"error": "invalid_client"}))
    assert "Microsoft Graph 401" in str(e.value) and SECRET not in str(e.value)


def test_429_waits_retry_after_then_succeeds():
    sleeps = []
    run(graph([httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(202)]), sleeps)
    assert sleeps == [7]


def test_5xx_gives_up_after_four_tries():
    sleeps = []
    with pytest.raises(mailer.MailError, match="503") as e:
        run(graph([httpx.Response(503)] * 4), sleeps)
    assert sleeps == [2, 4, 8] and SECRET not in str(e.value)


def test_400_raises_mail_error_with_graph_message():
    with pytest.raises(mailer.MailError, match="Invalid recipient") as e:
        run(graph([httpx.Response(400, json={"error": {"message": "Invalid recipient"}})]))
    assert not isinstance(e.value, mailer.AuthError)


def test_timeout_on_send_is_unknown():
    def boom():
        raise httpx.ReadTimeout("slow")

    with pytest.raises(mailer.SendUnknown) as e:
        run(graph([boom]))
    assert SECRET not in str(e.value)


def test_timeout_on_token_is_mail_error_not_unknown():
    def handler(request):
        raise httpx.ConnectTimeout("slow")

    with pytest.raises(mailer.MailError, match="Could not reach Microsoft sign-in") as e:
        run(handler)
    assert not isinstance(e.value, mailer.SendUnknown)


def test_connect_timeout_on_send_is_mail_error_not_unknown():
    def boom():
        raise httpx.ConnectTimeout("never connected")

    with pytest.raises(mailer.MailError, match="Could not reach Microsoft Graph") as e:
        run(graph([boom]))
    assert not isinstance(e.value, mailer.SendUnknown)


@pytest.mark.parametrize("exc", [httpx.ReadError("reset"), httpx.RemoteProtocolError("eof"), httpx.WriteError("w")])
def test_other_transport_errors_on_send_are_unknown(exc):
    def boom():
        raise exc

    with pytest.raises(mailer.SendUnknown, match="may have been sent"):
        run(graph([boom]))


@pytest.mark.parametrize("reply", [
    httpx.Response(200, text="<html>proxy</html>"),
    httpx.Response(200, json={"expires_in": 3600}),
])
def test_odd_token_reply_is_mail_error(reply):
    with pytest.raises(mailer.MailError, match="Unexpected reply from Microsoft sign-in") as e:
        run(lambda r: reply)
    assert "proxy" not in str(e.value)


# ---- deliver: draft + upload session -------------------------------------------------

BASE = "https://graph.microsoft.com/v1.0/users/primark@pac-d.com/messages"
UPLOAD = "https://upload.example/session/abc"


def _msg(*sizes):
    atts = [mailer.Attachment(f"f{i}.bin", "application/octet-stream", b"x" * n,
                              content_id="logo" if n < 100 else None) for i, n in enumerate(sizes)]
    return mailer.build_message(["a@x.com"], "S", "<p>hi</p>", atts)


def drive(message, routes, sleeps=None):
    """Run deliver on a router. routes: (method, url-suffix, response | callable | list popped in turn)."""
    seen = drive.seen = []
    sleeps = [] if sleeps is None else sleeps

    def handler(request):
        seen.append(request)
        if "oauth2/v2.0/token" in request.url.path:
            return httpx.Response(200, json={"access_token": "tok-1", "expires_in": 3600})
        for m, suffix, resp in routes:
            if request.method == m and str(request.url).endswith(suffix):
                if isinstance(resp, list):
                    resp = resp.pop(0) if len(resp) > 1 else resp[0]
                return resp() if callable(resp) else resp
        raise AssertionError(f"unexpected {request.method} {request.url}")

    with patch("tps.mailer._http", lambda: httpx.Client(transport=httpx.MockTransport(handler))), \
         patch("tps.mailer._sleep", sleeps.append):
        mailer.deliver(message)
    return [r for r in seen if "oauth2" not in r.url.path]


def happy():
    return [("POST", BASE, httpx.Response(201, json={"id": "D1"})),
            ("POST", "/D1/attachments/createUploadSession", httpx.Response(201, json={"uploadUrl": UPLOAD})),
            ("PUT", UPLOAD, [httpx.Response(200), httpx.Response(201)]),
            ("POST", "/D1/send", httpx.Response(202)),
            ("DELETE", "/D1", httpx.Response(204))]


def test_deliver_small_uses_sendmail():
    calls = drive(_msg(50, 1000), [("POST", "/sendMail", httpx.Response(202))])
    assert [(r.method, r.url.path.split("/")[-1]) for r in calls] == [("POST", "sendMail")]


def test_deliver_over_10mb_refused_before_any_request():
    with pytest.raises(mailer.MailError) as e:
        drive(_msg(10_000_001), [])
    assert str(e.value) == "attachments too large (10.0 MB, limit 10 MB)"
    assert drive.seen == []


def test_deliver_large_goes_through_a_draft():
    import json as _j
    routes = happy()
    routes.insert(1, ("POST", "/D1/attachments", httpx.Response(201, json={})))
    calls = drive(_msg(3_500_000, 20_000, 50), routes)
    assert [r.method for r in calls] == ["POST", "POST", "PUT", "PUT", "POST", "POST"]
    draft = _j.loads(calls[0].content)
    assert [a["name"] for a in draft["attachments"]] == ["f2.bin"] and "saveToSentItems" not in draft
    assert _j.loads(calls[4].content)["name"] == "f1.bin"
    assert _j.loads(calls[1].content) == {"AttachmentItem": {
        "attachmentType": "file", "name": "f0.bin", "size": 3_500_000, "contentType": "application/octet-stream"}}
    puts = calls[2:4]
    assert [p.headers["Content-Range"] for p in puts] == ["bytes 0-3276799/3500000", "bytes 3276800-3499999/3500000"]
    assert all("Authorization" not in p.headers for p in puts)
    assert calls[0].headers["Authorization"] == "Bearer tok-1"
    assert calls[-1].url.path.endswith("/D1/send")


def test_chunks_end_exactly_at_total():
    calls = drive(_msg(2 * mailer.CHUNK), happy())
    puts = [r for r in calls if r.method == "PUT"]
    assert [p.headers["Content-Range"] for p in puts] == ["bytes 0-3276799/6553600", "bytes 3276800-6553599/6553600"]


def test_upload_failure_deletes_the_draft():
    routes = happy()
    routes[2] = ("PUT", UPLOAD, httpx.Response(400, json={"error": {"message": "bad chunk"}}))
    with pytest.raises(mailer.MailError, match="bad chunk") as e:
        drive(_msg(3_500_000), routes)
    assert not isinstance(e.value, mailer.SendUnknown)
    assert [r.method for r in drive.seen if r.url.path.endswith("/D1")] == ["DELETE"]


def test_failed_delete_is_swallowed_and_original_error_raised():
    routes = happy()
    routes[2] = ("PUT", UPLOAD, httpx.Response(400, json={"error": {"message": "bad chunk"}}))
    routes[4] = ("DELETE", "/D1", httpx.Response(400))
    with pytest.raises(mailer.MailError, match="bad chunk"):
        drive(_msg(3_500_000), routes)


def test_send_timeout_keeps_the_draft():
    def boom():
        raise httpx.ReadTimeout("slow")

    routes = happy()
    routes[3] = ("POST", "/D1/send", boom)
    with pytest.raises(mailer.SendUnknown):
        drive(_msg(3_500_000), routes)
    assert not [r for r in drive.seen if r.method == "DELETE"]


def test_draft_403_is_the_permission_message():
    with pytest.raises(mailer.MailError) as e:
        drive(_msg(3_500_000), [("POST", BASE, httpx.Response(403))])
    assert str(e.value) == mailer.READWRITE_MSG and not isinstance(e.value, mailer.AuthError)


def test_draft_429_retries():
    sleeps = []
    routes = happy()
    routes[0] = ("POST", BASE, [httpx.Response(429, headers={"Retry-After": "3"}),
                                httpx.Response(201, json={"id": "D1"})])
    drive(_msg(3_500_000), routes, sleeps)
    assert sleeps == [3]


def test_draft_5xx_is_a_plain_error_without_retry():
    sleeps = []
    with pytest.raises(mailer.MailError) as e:
        drive(_msg(3_500_000), [("POST", BASE, httpx.Response(503))], sleeps)
    assert not isinstance(e.value, mailer.SendUnknown)
    assert sleeps == [] and len([r for r in drive.seen if r.url.path.endswith("/messages")]) == 1


def test_upload_min_is_2_5mb():
    assert mailer.UPLOAD_MIN == 2_500_000


def test_secret_never_in_draft_errors(caplog):
    routes = happy()
    routes[1] = ("POST", "/D1/attachments/createUploadSession",
                 httpx.Response(500, json={"error_description": SECRET, "error": {"code": "x"}}))
    routes[4] = ("DELETE", "/D1", httpx.Response(500, json={"error_description": SECRET}))
    with pytest.raises(mailer.MailError) as e:
        drive(_msg(3_500_000), routes, sleeps=[])
    assert SECRET not in str(e.value) and SECRET not in caplog.text and "tok-1" not in caplog.text


def test_send_5xx_is_unknown_without_retry_and_keeps_the_draft():
    routes = happy()
    routes[3] = ("POST", "/D1/send", httpx.Response(503))
    sleeps = []
    with pytest.raises(mailer.SendUnknown):
        drive(_msg(3_500_000), routes, sleeps)
    assert sleeps == [] and len([r for r in drive.seen if r.url.path.endswith("/send")]) == 1
    assert not [r for r in drive.seen if r.method == "DELETE"]


def test_send_403_is_permission_message_and_deletes_draft():
    routes = happy()
    routes[3] = ("POST", "/D1/send", httpx.Response(403))
    with pytest.raises(mailer.MailError) as e:
        drive(_msg(3_500_000), routes)
    assert str(e.value) == mailer.READWRITE_MSG
    assert [r.method for r in drive.seen if r.url.path.endswith("/D1")] == ["DELETE"]


def test_chunk_429_is_retried():
    sleeps = []
    routes = happy()
    routes[2] = ("PUT", UPLOAD, [httpx.Response(429, headers={"Retry-After": "2"}),
                                 httpx.Response(200), httpx.Response(201)])
    drive(_msg(3_500_000), routes, sleeps)
    assert sleeps == [2]


def test_connect_error_on_put_is_mail_error_and_deletes_draft():
    def boom():
        raise httpx.ConnectError("no")

    routes = happy()
    routes[2] = ("PUT", UPLOAD, boom)
    with pytest.raises(mailer.MailError) as e:
        drive(_msg(3_500_000), routes)
    assert not isinstance(e.value, mailer.SendUnknown)
    assert [r.method for r in drive.seen if r.url.path.endswith("/D1")] == ["DELETE"]


def test_put_401_is_upload_session_expired():
    routes = happy()
    routes[2] = ("PUT", UPLOAD, httpx.Response(401))
    with pytest.raises(mailer.MailError, match="upload session expired") as e:
        drive(_msg(3_500_000), routes)
    assert not isinstance(e.value, mailer.AuthError)


def test_malformed_draft_reply_is_mail_error_and_malformed_session_deletes():
    with pytest.raises(mailer.MailError):
        drive(_msg(3_500_000), [("POST", BASE, httpx.Response(201, json={}))])
    routes = happy()
    routes[1] = ("POST", "/D1/attachments/createUploadSession", httpx.Response(201, json={}))
    with pytest.raises(mailer.MailError):
        drive(_msg(3_500_000), routes)
    assert [r.method for r in drive.seen if r.url.path.endswith("/D1")] == ["DELETE"]


def test_mid_size_attachments_are_added_one_by_one():
    import json as _j
    routes = [("POST", BASE, httpx.Response(201, json={"id": "D1"})),
              ("POST", "/D1/attachments", httpx.Response(201, json={})),
              ("POST", "/D1/send", httpx.Response(202))]
    calls = drive(_msg(2_499_999, 2_499_999, 50), routes)
    assert [r.url.path.split("messages")[-1] for r in calls] == ["", "/D1/attachments", "/D1/attachments", "/D1/send"]
    draft = _j.loads(calls[0].content)
    assert [a["isInline"] for a in draft["attachments"]] == [True]
    assert [_j.loads(c.content)["name"] for c in calls[1:3]] == ["f0.bin", "f1.bin"]
    assert all(len(c.content) < 4_000_000 for c in calls)
