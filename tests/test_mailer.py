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
