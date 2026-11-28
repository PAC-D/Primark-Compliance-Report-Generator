"""Sends mail from the shared mailbox through Microsoft Graph (sendMail).

Client-credentials token, cached in memory. Settings are read from the
environment at call time. The secret and the token are never logged or
put in an error message.
"""

import base64
import json
import os
import time
from dataclasses import dataclass

import httpx

_KEYS = ("MS_TENANT_ID", "MS_CLIENT_ID", "MS_CLIENT_SECRET", "MAIL_FROM")
_SCOPE = "https://graph.microsoft.com/.default"
_TRIES = 4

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


def send_mail(message: dict) -> None:
    """POST sendMail (HTTP 202 is success). Raises MailError, AuthError or SendUnknown."""
    global _token
    url = f"https://graph.microsoft.com/v1.0/users/{_env('MAIL_FROM')}/sendMail"
    refreshed = False
    attempt = 0
    with _http() as client:
        while True:
            had_cache = _token is not None
            token = _get_token(client)
            try:
                r = client.post(url, json=message, headers={"Authorization": f"Bearer {token}"})
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):  # never sent
                raise MailError("Could not reach Microsoft Graph") from None
            except httpx.TransportError:  # anything else: the request may have gone out
                raise SendUnknown("Lost contact with Microsoft Graph; the email may have been sent") from None
            if r.status_code == 202:
                return
            if r.status_code == 401 and had_cache and not refreshed:
                _token, refreshed = None, True
                continue
            if r.status_code in (401, 403):
                raise AuthError(r.status_code)
            if r.status_code == 429 or r.status_code >= 500:
                attempt += 1
                if attempt >= _TRIES:
                    raise MailError(f"Microsoft Graph kept failing (HTTP {r.status_code}): {_graph_message(r)}")
                retry_after = r.headers.get("Retry-After", "")
                _sleep(min(int(retry_after), 60) if retry_after.isdigit() else 2 ** attempt)
                continue
            raise MailError(_graph_message(r))
