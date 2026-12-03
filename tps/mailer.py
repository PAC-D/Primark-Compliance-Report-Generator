"""Sends mail from the shared mailbox through Microsoft Graph (sendMail).

Client-credentials token, cached in memory. Settings are read from the
environment at call time. The secret and the token are never logged or
put in an error message.
"""

import base64
import json
import logging
import os
import time
from dataclasses import dataclass

import httpx

_KEYS = ("MS_TENANT_ID", "MS_CLIENT_ID", "MS_CLIENT_SECRET", "MAIL_FROM")
_SCOPE = "https://graph.microsoft.com/.default"
_TRIES = 4
MAX_ATTACHMENTS = 10_000_000
SIMPLE_LIMIT = 4_000_000
UPLOAD_MIN = 2_500_000
CHUNK = 3_276_800  # 10 x 320 KiB, as Graph requires
READWRITE_MSG = ("large attachments need the Mail.ReadWrite permission for primark@pac-d.com "
                 "(ask the Microsoft 365 admin)")
log = logging.getLogger(__name__)

_token: tuple[str, float] | None = None  # (access token, expires_at)
_sleep = time.sleep


@dataclass
class Attachment:
    name: str
    content_type: str
    content: bytes
    content_id: str | None = None  # set -> shown inline in the body


class MailError(Exception):
    """A failure specific to this message; the job can go on to the next one."""


class AuthError(MailError):
    """401/403: the credentials are wrong or expired, so the whole job stops."""

    def __init__(self, status: int):
        super().__init__(
            f"Email sending credentials expired or invalid (Microsoft Graph {status}). "
            "Ask the Microsoft 365 admin to check the app's secret and Mail.Send permission."
        )


class SendUnknown(MailError):
    """Timed out after the request went out: Graph may or may not have sent it."""


def _http() -> httpx.Client:
    return httpx.Client(timeout=60)


def _env(key: str) -> str:
    return os.environ.get(key, "").strip()


def configured() -> bool:
    return all(_env(k) for k in _KEYS)


def build_message(to: list[str], subject: str, html: str, attachments: list[Attachment]) -> dict:
    return {
        "message": {
            "subject": subject,
            "body": {"contentType": "HTML", "content": html},
            "toRecipients": [{"emailAddress": {"address": a}} for a in to],
            "attachments": [
                {
                    "@odata.type": "#microsoft.graph.fileAttachment",
                    "name": a.name,
                    "contentType": a.content_type,
                    "contentBytes": base64.b64encode(a.content).decode(),
                    "isInline": a.content_id is not None,
                    **({"contentId": a.content_id} if a.content_id else {}),
                }
                for a in attachments
            ],
        },
        "saveToSentItems": True,
    }


def request_size(message: dict) -> int:
    return len(json.dumps(message).encode())


def _get_token(client: httpx.Client) -> str:
    global _token
    if _token and _token[1] - time.time() > 60:
        return _token[0]
    url = f"https://login.microsoftonline.com/{_env('MS_TENANT_ID')}/oauth2/v2.0/token"
    try:
        r = client.post(url, data={
            "grant_type": "client_credentials",
            "scope": _SCOPE,
            "client_id": _env("MS_CLIENT_ID"),
            "client_secret": _env("MS_CLIENT_SECRET"),
        })
    except httpx.TransportError:
        raise MailError("Could not reach Microsoft sign-in") from None
    if r.status_code in (400, 401, 403):  # bad/expired secret, wrong tenant or client id
        raise AuthError(r.status_code)
    if r.status_code != 200:
        raise MailError(f"Microsoft sign-in failed (HTTP {r.status_code})")
    try:
        body = r.json()
        _token = (body["access_token"], time.time() + int(body.get("expires_in", 3600)))
    except (ValueError, KeyError, TypeError, AttributeError):
        raise MailError("Unexpected reply from Microsoft sign-in") from None
    return _token[0]


def _graph_message(r: httpx.Response) -> str:
    try:
        return r.json()["error"]["message"]
    except Exception:
        return f"HTTP {r.status_code}"


def _call(client, method, url, *, json=None, content=None, headers=None, authed=True,
          ok=(200, 201, 202, 204), on_403=None, may_have_sent=False,
          unknown_5xx=False, retry_5xx=True):
    """One Graph request with the shared rules: token, one 401 refresh, 429/5xx retry."""
    global _token
    refreshed = False
    attempt = 0
    while True:
        had_cache = _token is not None
        h = dict(headers or {})
        if authed:
            h["Authorization"] = f"Bearer {_get_token(client)}"
        try:
            r = client.request(method, url, json=json, content=content, headers=h)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):  # never sent
            raise MailError("Could not reach Microsoft Graph") from None
        except httpx.TransportError:  # anything else: the request may have gone out
            if may_have_sent:
                raise SendUnknown("Lost contact with Microsoft Graph; the email may have been sent") from None
            raise MailError("Could not reach Microsoft Graph") from None
        if r.status_code in ok:
            return r
        if r.status_code == 401 and authed and had_cache and not refreshed:
            _token, refreshed = None, True
            continue
        if r.status_code == 403 and on_403:
            raise MailError(on_403)
        if r.status_code == 401 and not authed:
            raise MailError("upload session expired")
        if r.status_code in (401, 403):
            raise AuthError(r.status_code)
        if r.status_code >= 500 and unknown_5xx:  # Graph may have sent it; a retry could not tell
            raise SendUnknown(f"Microsoft Graph failed (HTTP {r.status_code}) after the send; the email may have been sent")
        if r.status_code >= 500 and not retry_5xx:  # a retry could leave an orphan, sendable draft
            raise MailError(f"Microsoft Graph failed (HTTP {r.status_code}): {_graph_message(r)}")
        if r.status_code == 429 or r.status_code >= 500:
            attempt += 1
            if attempt >= _TRIES:
                raise MailError(f"Microsoft Graph kept failing (HTTP {r.status_code}): {_graph_message(r)}")
            retry_after = r.headers.get("Retry-After", "")
            _sleep(min(int(retry_after), 60) if retry_after.isdigit() else 2 ** attempt)
            continue
        raise MailError(_graph_message(r))


def send_mail(message: dict) -> None:
    """POST sendMail (HTTP 202 is success). Raises MailError, AuthError or SendUnknown."""
    url = f"https://graph.microsoft.com/v1.0/users/{_env('MAIL_FROM')}/sendMail"
    with _http() as client:
        _call(client, "POST", url, json=message, ok=(202,), may_have_sent=True)


def attachments_size(message: dict) -> int:
    return sum(len(base64.b64decode(a["contentBytes"])) for a in message["message"].get("attachments", []))


def deliver(message: dict) -> None:
    """Send one message: one call when small, else a draft + upload sessions (up to 10 MB)."""
    raw = attachments_size(message)
    if raw > MAX_ATTACHMENTS:
        raise MailError(f"attachments too large ({raw / 1_000_000:.1f} MB, limit 10 MB)")
    if request_size(message) <= SIMPLE_LIMIT:
        return send_mail(message)
    base = f"https://graph.microsoft.com/v1.0/users/{_env('MAIL_FROM')}/messages"
    atts = message["message"].get("attachments", [])
    # The draft carries only body, recipients and inline logos; every other attachment is added on
    # its own so no single request is near Graph's 4 MB limit.
    draft = {**message["message"], "attachments": [a for a in atts if a.get("isInline")]}
    kw = {"on_403": READWRITE_MSG}
    with _http() as client:
        r = _call(client, "POST", base, json=draft, retry_5xx=False, **kw)
        try:
            draft_id = r.json()["id"]
        except (ValueError, KeyError, TypeError):
            raise MailError("Unexpected reply from Microsoft Graph") from None
        try:
            for a in (a for a in atts if not a.get("isInline")):
                data = base64.b64decode(a["contentBytes"])
                if len(data) < UPLOAD_MIN:
                    _call(client, "POST", f"{base}/{draft_id}/attachments", json=a, **kw)
                    continue
                item = {"attachmentType": "file", "name": a["name"], "size": len(data),
                        "contentType": a["contentType"]}
                session = _call(client, "POST", f"{base}/{draft_id}/attachments/createUploadSession",
                                json={"AttachmentItem": item}, **kw)
                upload_url = session.json()["uploadUrl"]
                for start in range(0, len(data), CHUNK):
                    chunk = data[start:start + CHUNK]
                    _call(client, "PUT", upload_url, content=chunk, authed=False, **kw,
                          headers={"Content-Range": f"bytes {start}-{start + len(chunk) - 1}/{len(data)}"})
            _call(client, "POST", f"{base}/{draft_id}/send", ok=(202,), may_have_sent=True,
                  unknown_5xx=True, **kw)
        except SendUnknown:
            raise  # it may have gone out: keep the draft
        except Exception as e:
            try:
                _call(client, "DELETE", f"{base}/{draft_id}")
            except Exception as d:
                log.warning("Could not delete draft email (%s)", type(d).__name__)
            if isinstance(e, MailError):
                raise
            raise MailError("Unexpected reply from Microsoft Graph") from None
