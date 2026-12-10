"""
Tests for ocellio.mail — transactional mail via the Postal HTTP API.

Contract under test (foundation for the future magic-link login):
- send_mail POSTs to {postal_url}/api/v1/send/message with X-Server-API-Key
  and returns Postal's message_id on success.
- Postal answers HTTP 200 with {"status": "error", ...} on API-level errors —
  those must raise MailError (the HTTP code alone is NOT enough).
- EVERY failure mode surfaces as MailError: httpx transport errors AND
  httpx.InvalidURL (not an HTTPError subclass!), non-JSON bodies, valid JSON
  of the wrong shape, success responses without a message_id.
- Configuration gate: postal_url, postal_api_key AND mail_from must all be
  set; each one alone missing disables sending before any network I/O.
- CRLF/comma smuggling in recipient/subject/reply_to/tag is rejected before
  any network I/O (defense-in-depth for user-supplied magic-link addresses).
- No recipient addresses, bodies, or Postal plaintext in logs or in
  str(MailError); Postal's text rides on the .postal_message attribute.

All network I/O is mocked with httpx.MockTransport injected via the explicit
transport= parameter (same pattern as HttpEmbedder in test_embedder_client).
"""
from __future__ import annotations

import json
import logging

import httpx
import pytest

from ocellio import mail
from ocellio.mail import MailError, MailNotConfiguredError
from ocellio.settings import settings


SUCCESS_BODY = {
    "status": "success",
    "time": 0.1,
    "flags": {},
    "data": {
        "message_id": "abc123@rp.po.example.com",
        "messages": {"rcpt@example.com": {"id": 7, "token": "tok"}},
    },
}


@pytest.fixture
def configured(monkeypatch):
    # Trailing slash on purpose: pins the rstrip("/") URL normalisation —
    # a real-world env value shape that must not produce "//api/...".
    monkeypatch.setattr(settings, "postal_url", "https://postal.example.com/")
    monkeypatch.setattr(settings, "postal_api_key", "test-key")
    monkeypatch.setattr(settings, "mail_from", "ocellio <noreply@example.com>")


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


async def test_send_mail_posts_to_postal_and_returns_message_id(configured):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["api_key"] = request.headers.get("X-Server-API-Key")
        seen["body"] = json.loads(request.content)
        seen["timeout"] = request.extensions.get("timeout")
        return httpx.Response(200, json=SUCCESS_BODY)

    message_id = await mail.send_mail(
        to="rcpt@example.com",
        subject="Hello",
        plain_body="Hi there",
        transport=httpx.MockTransport(handler),
    )

    assert message_id == "abc123@rp.po.example.com"
    assert seen["url"] == "https://postal.example.com/api/v1/send/message"
    assert seen["api_key"] == "test-key"
    assert seen["body"]["to"] == ["rcpt@example.com"]
    assert seen["body"]["from"] == "ocellio <noreply@example.com>"
    assert seen["body"]["subject"] == "Hello"
    assert seen["body"]["plain_body"] == "Hi there"
    # html_body omitted entirely when not given (Postal treats "" as content).
    assert "html_body" not in seen["body"]
    # settings.mail_timeout must actually reach the client — a silently
    # dropped kwarg falls back to httpx's 5s default, timeout=None hangs
    # forever (the hang-forever mode settings.py flags as prod-audit HIGH).
    assert seen["timeout"]["read"] == settings.mail_timeout
    assert seen["timeout"]["connect"] == settings.mail_timeout


async def test_send_mail_accepts_recipient_list_and_optional_fields(configured):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=SUCCESS_BODY)

    await mail.send_mail(
        to=["a@example.com", "b@example.com"],
        subject="s",
        plain_body="p",
        html_body="<p>p</p>",
        tag="magic-link",
        reply_to="reply@example.com",
        transport=httpx.MockTransport(handler),
    )

    assert seen["body"]["to"] == ["a@example.com", "b@example.com"]
    assert seen["body"]["html_body"] == "<p>p</p>"
    assert seen["body"]["tag"] == "magic-link"
    assert seen["body"]["reply_to"] == "reply@example.com"


# ---------------------------------------------------------------------------
# Error handling — every failure mode must surface as MailError
# ---------------------------------------------------------------------------


async def test_api_level_error_raises_mail_error_without_postal_plaintext(configured):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "status": "error", "time": 0.1, "flags": {},
            "data": {"code": "UnauthenticatedFromAddress",
                     "message": "The From address rcpt@example.com is not authorised"},
        })

    with pytest.raises(MailError) as exc:
        await mail.send_mail(to="rcpt@example.com", subject="s", plain_body="p",
                             transport=httpx.MockTransport(handler))
    # str(exc) reaches generic exception loggers (Starlette middleware, Sentry)
    # unfiltered — it carries the machine code only. Postal's plaintext (which
    # can echo recipient addresses) rides on .postal_message for callers that
    # deliberately want it.
    assert "UnauthenticatedFromAddress" in str(exc.value)
    assert "rcpt@example.com" not in str(exc.value)
    assert exc.value.postal_message == (
        "The From address rcpt@example.com is not authorised")


async def test_http_error_raises_mail_error(configured):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    with pytest.raises(MailError):
        await mail.send_mail(to="rcpt@example.com", subject="s", plain_body="p",
                             transport=httpx.MockTransport(handler))


async def test_network_error_raises_mail_error(configured):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    with pytest.raises(MailError):
        await mail.send_mail(to="rcpt@example.com", subject="s", plain_body="p",
                             transport=httpx.MockTransport(handler))


async def test_invalid_url_raises_mail_error(configured, monkeypatch):
    # httpx.InvalidURL is NOT a subclass of httpx.HTTPError (verified against
    # httpx 0.28) — a typo'd OCELLIO_POSTAL_URL must still become MailError.
    monkeypatch.setattr(settings, "postal_url", "https://postal.example.com:abc")

    with pytest.raises(MailError):
        await mail.send_mail(to="rcpt@example.com", subject="s", plain_body="p")


async def test_invalid_json_response_raises_mail_error(configured):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>not json</html>")

    with pytest.raises(MailError):
        await mail.send_mail(to="rcpt@example.com", subject="s", plain_body="p",
                             transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("body", [
    [],                                   # valid JSON, top level not an object
    "ok",
    {"status": "success", "data": [1]},   # data not an object
    {"status": "error", "data": [1]},
])
async def test_wrong_shape_json_raises_mail_error(configured, body):
    # A misconfigured upstream (proxy/LB/API gateway envelope) answering 200
    # with off-contract JSON must not escape as AttributeError.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    with pytest.raises(MailError):
        await mail.send_mail(to="rcpt@example.com", subject="s", plain_body="p",
                             transport=httpx.MockTransport(handler))


async def test_success_without_message_id_raises_mail_error(configured):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "status": "success", "time": 0.1, "flags": {}, "data": {}})

    with pytest.raises(MailError):
        await mail.send_mail(to="rcpt@example.com", subject="s", plain_body="p",
                             transport=httpx.MockTransport(handler))


# ---------------------------------------------------------------------------
# Header-/address-smuggling guard (before any network I/O)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kwargs", [
    {"to": "victim@example.com\r\nBcc: x@evil.example"},
    {"to": "victim@example.com, attacker@evil.example"},   # Postal splits on comma
    {"to": ["ok@example.com", "bad@example.com\n"]},
    {"subject": "Hi\r\nX-Injected: 1"},
    {"reply_to": "a@example.com\r"},
    {"tag": "magic\nlink"},
])
async def test_smuggling_attempts_rejected_before_network_io(configured, kwargs):
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("must reject before any network I/O")

    call = {"to": "rcpt@example.com", "subject": "s", "plain_body": "p",
            "transport": httpx.MockTransport(handler)}
    call.update(kwargs)
    with pytest.raises(MailError):
        await mail.send_mail(**call)


# ---------------------------------------------------------------------------
# Configuration gate
# ---------------------------------------------------------------------------


async def test_unconfigured_raises_before_any_network_io(monkeypatch):
    monkeypatch.setattr(settings, "postal_url", "")
    monkeypatch.setattr(settings, "postal_api_key", "")

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("network I/O must not happen when unconfigured")

    with pytest.raises(MailNotConfiguredError):
        await mail.send_mail(to="rcpt@example.com", subject="s", plain_body="p",
                             transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("field", ["postal_url", "postal_api_key", "mail_from"])
def test_is_configured_requires_each_setting(monkeypatch, field):
    monkeypatch.setattr(settings, "postal_url", "https://postal.example.com")
    monkeypatch.setattr(settings, "postal_api_key", "k")
    monkeypatch.setattr(settings, "mail_from", "noreply@example.com")
    assert mail.is_configured() is True

    monkeypatch.setattr(settings, field, "")
    assert mail.is_configured() is False


def test_mail_not_configured_error_is_mail_error():
    assert issubclass(MailNotConfiguredError, MailError)


# ---------------------------------------------------------------------------
# Log hygiene: recipients and bodies never appear in logs
# ---------------------------------------------------------------------------


async def test_logs_never_contain_recipient_or_body(configured, caplog):
    def ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=SUCCESS_BODY)

    def fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "status": "error", "time": 0.1, "flags": {},
            "data": {"code": "SomeError",
                     "message": "secret-rcpt@example.com rejected"},
        })

    with caplog.at_level(logging.DEBUG, logger="ocellio.mail"):
        await mail.send_mail(to="secret-rcpt@example.com", subject="s",
                             plain_body="secret-body",
                             transport=httpx.MockTransport(ok))
        with pytest.raises(MailError):
            await mail.send_mail(to="secret-rcpt@example.com", subject="s",
                                 plain_body="secret-body",
                                 transport=httpx.MockTransport(fail))

    assert "secret-rcpt" not in caplog.text
    assert "secret-body" not in caplog.text
