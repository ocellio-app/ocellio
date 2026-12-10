"""
ocellio.mail — transactional mail via the Postal HTTP API.

Foundation for the magic-link login (and any future notification mail).
One function, one transport: send_mail POSTs to Postal's message-submission
endpoint and returns the accepted message_id. Delivery itself is asynchronous
on the Postal side — an accepted message can still soft-/hard-fail later, so
callers that care must not treat a returned message_id as "delivered".

Configuration (env, OCELLIO_ prefix): postal_url, postal_api_key, mail_from.
postal_api_key follows the secret_key convention — empty default, env-only,
never logged. While any of the three is unset, is_configured() is False and
send_mail raises MailNotConfiguredError before any network I/O, so a deploy
without mail credentials stays fully functional minus mail.

Failure contract: EVERY failure mode raises MailError — transport errors,
a misconfigured URL, non-200 responses, non-JSON bodies, valid JSON of the
wrong shape, API-level {"status": "error"} answers, and success responses
without a message_id.

Log/exception hygiene: recipient addresses and message bodies never reach
the log — only recipient counts and Postal message ids. str(MailError)
carries machine-readable codes only; Postal's plaintext error (which can
echo addresses back) rides on the .postal_message attribute for callers
that deliberately want it.

Smuggling guard: CR/LF in to/subject/reply_to/tag and commas inside a
single recipient are rejected before any I/O. Postal splits recipient
strings on commas and builds the message from raw values server-side, so
this is the only defense line we control when the magic-link flow later
feeds user-typed addresses in here.
"""
from __future__ import annotations

import logging
from collections.abc import Sequence

import httpx

from ocellio.settings import settings

_log = logging.getLogger("ocellio.mail")

_SEND_PATH = "/api/v1/send/message"


class MailError(Exception):
    """Sending failed. str() carries codes only; .postal_message the detail."""

    def __init__(self, message: str, *, postal_message: str | None = None):
        super().__init__(message)
        self.postal_message = postal_message


class MailNotConfiguredError(MailError):
    """Mail settings incomplete — sending is disabled on this deployment."""


def is_configured() -> bool:
    return bool(settings.postal_url and settings.postal_api_key
                and settings.mail_from)


def _reject_smuggling(recipients: list[str], subject: str,
                      reply_to: str | None, tag: str | None) -> None:
    for name, value in (("subject", subject), ("reply_to", reply_to),
                        ("tag", tag)):
        if value is not None and ("\r" in value or "\n" in value):
            raise MailError(f"CR/LF rejected in {name}")
    for rcpt in recipients:
        if "\r" in rcpt or "\n" in rcpt:
            raise MailError("CR/LF rejected in recipient")
        if "," in rcpt:
            # Postal splits on commas server-side — one address per element.
            raise MailError("comma rejected in recipient (one address per "
                            "list element)")


async def send_mail(*, to: str | Sequence[str], subject: str, plain_body: str,
                    html_body: str | None = None, tag: str | None = None,
                    reply_to: str | None = None,
                    transport: httpx.AsyncBaseTransport | None = None) -> str:
    """
    Submit one message to Postal; return Postal's message_id.

    Postal answers HTTP 200 even for API-level failures and signals them via
    {"status": "error"} in the body — both layers are checked here.
    """
    if not is_configured():
        raise MailNotConfiguredError(
            "mail disabled: set OCELLIO_POSTAL_URL, OCELLIO_POSTAL_API_KEY "
            "and OCELLIO_MAIL_FROM")

    recipients = [to] if isinstance(to, str) else list(to)
    _reject_smuggling(recipients, subject, reply_to, tag)

    payload: dict[str, object] = {
        "to": recipients,
        "from": settings.mail_from,
        "subject": subject,
        "plain_body": plain_body,
    }
    # Optional fields are omitted entirely rather than sent as null/"" —
    # Postal treats an empty html_body as real (empty) HTML content.
    if html_body is not None:
        payload["html_body"] = html_body
    if tag is not None:
        payload["tag"] = tag
    if reply_to is not None:
        payload["reply_to"] = reply_to

    url = settings.postal_url.rstrip("/") + _SEND_PATH
    client_kwargs: dict[str, object] = {"timeout": settings.mail_timeout}
    if transport is not None:
        client_kwargs["transport"] = transport

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:  # type: ignore[arg-type]
            resp = await client.post(
                url, json=payload,
                headers={"X-Server-API-Key": settings.postal_api_key})
    # httpx.InvalidURL is NOT under httpx.HTTPError (checked on httpx 0.28) —
    # without it a typo'd OCELLIO_POSTAL_URL would escape the MailError
    # contract as a raw InvalidURL.
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        _log.warning("postal request failed: %s recipients=%d",
                     type(exc).__name__, len(recipients))
        raise MailError(f"postal request failed: {type(exc).__name__}") from exc

    if resp.status_code != 200:
        _log.warning("postal returned HTTP %d recipients=%d",
                     resp.status_code, len(recipients))
        raise MailError(f"postal returned HTTP {resp.status_code}")

    try:
        body = resp.json()
    except ValueError as exc:
        raise MailError("postal returned a non-JSON response") from exc
    # A misbehaving upstream (proxy/LB/gateway envelope) can answer 200 with
    # off-contract JSON; without the shape checks that escapes as
    # AttributeError instead of MailError.
    if not isinstance(body, dict):
        raise MailError("postal returned JSON of unexpected shape")

    data = body.get("data")
    if not isinstance(data, dict):
        data = {}
    if body.get("status") != "success":
        code = data.get("code", "unknown")
        _log.warning("postal API error code=%s recipients=%d",
                     code, len(recipients))
        raise MailError(f"postal API error {code}",
                        postal_message=data.get("message"))

    message_id = data.get("message_id")
    if not message_id:
        raise MailError("postal success response missing message_id")

    _log.info("mail submitted: recipients=%d message_id=%s",
              len(recipients), message_id)
    return message_id
