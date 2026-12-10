"""Consent names where the code goes (AUTH-04, task 06ad32b9-2069).

Anyone can register a client with any https redirect and send a signed-in
admin a consent link. The consent marks a known AI app, an app on this
computer, or a foreign host; a foreign host needs a checkbox that names it,
and the POST checks it again.
"""
from __future__ import annotations

import secrets

import pytest

from ocellio.auth.oauth import register_client
from ocellio.auth.oauth_consent import host_class
from ocellio.settings import settings

from .test_oauth_routes import (
    _CHALLENGE, MCP_RESOURCE, _get, _inject_session, _make_app, _make_user, _post,
)

FOREIGN = "https://evil.example.com/cb"
KNOWN = "https://claude.ai/api/mcp/auth_callback"


@pytest.mark.parametrize("host,expected", [
    ("claude.ai", "known"), ("claude.com", "known"), ("chat.mistral.ai", "known"),
    ("localhost", "local"), ("127.0.0.1", "local"),
    ("evilclaude.ai", "foreign"), ("claude.ai.evil.com", "foreign"),
    ("example.com", "foreign"), ("", "foreign"),
])
def test_host_class(host, expected):
    assert host_class(host) == expected


def test_known_hosts_come_from_the_settings(monkeypatch):
    monkeypatch.setattr(settings, "oauth_known_redirect_hosts", "example.org, ")
    assert host_class("app.example.org") == "known"
    assert host_class("claude.ai") == "foreign"


async def _setup(pool, redirect):
    app = _make_app(pool)
    user = await _make_user(pool)
    async with pool.acquire() as conn:
        client = await register_client(conn, client_name="Some Client",
                                       redirect_uris=[redirect])
    session = await _inject_session(pool, user["id"])
    return app, client, session


async def _consent(pool, redirect):
    app, client, session = await _setup(pool, redirect)
    r = await _get(app, "/oauth/authorize", cookies={"ocellio_session": session}, params={
        "response_type": "code", "client_id": client["client_id"],
        "redirect_uri": redirect, "code_challenge": _CHALLENGE,
        "code_challenge_method": "S256", "resource": MCP_RESOURCE})
    assert r.status_code == 200
    return r.text


async def _decide(pool, redirect, action="allow", **extra):
    app, client, session = await _setup(pool, redirect)
    csrf = secrets.token_urlsafe(16)
    r = await _post(app, "/oauth/authorize",
                    cookies={"ocellio_session": session, "ocellio_csrf": csrf},
                    data={"action": action, "client_id": client["client_id"],
                          "redirect_uri": redirect, "code_challenge": _CHALLENGE,
                          "code_challenge_method": "S256", "resource": MCP_RESOURCE,
                          "csrf_token": csrf, **extra})
    async with pool.acquire() as conn:
        codes = await conn.fetchval(
            "SELECT count(*) FROM oauth_auth_codes WHERE client_id = $1::uuid",
            str(client["id"]))
    return r, codes


@pytest.mark.asyncio
async def test_foreign_host_shows_a_warning_and_a_required_checkbox(pool):
    html = await _consent(pool, FOREIGN)
    assert "consent-warn" in html and "Unknown destination" in html
    assert 'name="trust_host" value="evil.example.com" required' in html
    assert "Known AI app" not in html
    # Cancel must still work without the checkbox.
    assert 'value="deny" class="btn-ghost" formnovalidate' in html


@pytest.mark.asyncio
async def test_known_host_is_marked_and_needs_no_checkbox(pool):
    html = await _consent(pool, KNOWN)
    assert "Known AI app" in html
    assert "trust_host" not in html and "consent-warn" not in html


@pytest.mark.asyncio
async def test_localhost_is_an_app_on_this_computer(pool):
    html = await _consent(pool, "http://localhost:33418/callback")
    assert "App on this computer" in html and "trust_host" not in html


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{}, {"trust_host": "other.example.com"}, {"trust_host": ""}])
async def test_foreign_allow_without_the_matching_checkbox_issues_no_code(pool, extra):
    r, codes = await _decide(pool, FOREIGN, **extra)
    assert r.status_code == 400
    assert r.json()["detail"] == "host_confirmation_required"
    assert codes == 0


@pytest.mark.asyncio
async def test_foreign_allow_with_the_checkbox_issues_a_code(pool):
    r, codes = await _decide(pool, FOREIGN, trust_host="evil.example.com")
    assert r.status_code == 302 and "code=" in r.headers["location"]
    assert codes == 1


@pytest.mark.asyncio
async def test_foreign_cancel_works_without_the_checkbox(pool):
    r, codes = await _decide(pool, FOREIGN, action="deny")
    assert r.status_code == 302 and "error=access_denied" in r.headers["location"]
    assert codes == 0


@pytest.mark.asyncio
async def test_known_allow_needs_no_checkbox(pool):
    r, codes = await _decide(pool, KNOWN)
    assert r.status_code == 302 and codes == 1


@pytest.mark.asyncio
async def test_allow_event_records_the_redirect_host(pool):
    await _decide(pool, FOREIGN, trust_host="evil.example.com")
    async with pool.acquire() as conn:
        detail = await conn.fetchval(
            "SELECT detail FROM auth_events WHERE event_type = 'oauth_authorize_allow' "
            "ORDER BY seq DESC LIMIT 1")
    detail = detail if isinstance(detail, dict) else __import__("json").loads(detail)
    assert detail["redirect_host"] == "evil.example.com"
    assert detail["redirect_host_class"] == "foreign"
