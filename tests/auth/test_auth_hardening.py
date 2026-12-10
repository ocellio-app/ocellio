"""Auth hardening after the a48 review (task 06aca2a7).

1. The first-passkey rotation never extends a token's lifetime.
2. A client hammering the login while blocked leaves one rate_limit_hit per
   window, not one row per request.
3. Limiter keys: IPv6 on its /64; the key dict evicts in O(1).
4. /mcp: a bearer that resolved gets its own bucket — strangers' made-up
   bearers from the same egress IP cannot slow it down.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from httpx import ASGITransport

from ocellio.auth import rate_limit as rl_mod
from ocellio.auth.csrf import CSRF_COOKIE
from ocellio.auth.rate_limit import InProcessRateLimiter, RecentKeys, ReportThrottle
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token, create_user
from ocellio.client_ip import rate_key

from .test_onboarding import (
    _enroll_challenge, _enroll_finish_body, _fake_registration, _token_login,
)

CF_EDGE = "162.158.0.10"


# --- 3. keys and eviction ---------------------------------------------------

@pytest.mark.parametrize("ip,key", [
    ("2001:db8:1:2:aaaa::1", "2001:db8:1:2::/64"),
    ("2001:db8:1:2:ffff:ffff:ffff:ffff", "2001:db8:1:2::/64"),
    ("2001:db8:1:3::1", "2001:db8:1:3::/64"),
    ("::ffff:203.0.113.7", "203.0.113.7"),
    ("203.0.113.7", "203.0.113.7"),
    (None, "anon"), ("anon", "anon"), ("not-an-ip", "not-an-ip"),
])
def test_rate_key(ip, key):
    assert rate_key(ip) == key


def test_limiter_evicts_the_least_recently_hit_key(monkeypatch):
    monkeypatch.setattr(rl_mod.time, "monotonic", lambda: 0.0)
    rl = InProcessRateLimiter(limit=5, window_seconds=60, max_keys=3)
    for k in ("a", "b", "c"):
        rl.hit(k)
    rl.hit("a")              # a is now the most recent
    rl.hit("d")              # evicts b, the least recently hit
    assert list(rl._hits) == ["c", "a", "d"]


def test_full_dict_of_live_keys_costs_no_sweep(monkeypatch):
    """The old code swept all keys on every new key once the dict was full of
    live keys. Now a new key evicts exactly one."""
    monkeypatch.setattr(rl_mod.time, "monotonic", lambda: 0.0)
    rl = InProcessRateLimiter(limit=5, window_seconds=60, max_keys=100)
    for i in range(100):
        rl.hit(f"k{i}")
    assert not hasattr(rl, "_sweep")
    rl.hit("new")
    assert len(rl._hits) == 100 and "k0" not in rl._hits and "new" in rl._hits


def test_report_throttle_and_recent_keys_stay_bounded(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(rl_mod.time, "monotonic", lambda: clock[0])
    throttle, recent = ReportThrottle(60, max_keys=2), RecentKeys(60, max_keys=2)
    for k in ("a", "b", "c"):
        assert throttle.allow(k)
        recent.add(k)
    assert list(throttle._until) == ["b", "c"] and list(recent._until) == ["b", "c"]
    assert "a" not in recent and "c" in recent
    clock[0] += 61
    assert "c" not in recent


# --- 2. login flood and IPv6 rotation ----------------------------------------

def _client(web_app, client_ip: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=ASGITransport(app=web_app, client=(CF_EDGE, 443)),
                             base_url="https://testserver", follow_redirects=False,
                             headers={"CF-Connecting-IP": client_ip})


async def _rate_limit_rows(pool) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT detail FROM auth_events "
                                "WHERE event_type = 'rate_limit_hit' ORDER BY seq")
    return [json.loads(r["detail"]) for r in rows]


@pytest.mark.asyncio
async def test_login_flood_leaves_one_rate_limit_row(pool, web_app):
    async with _client(web_app, "203.0.113.50") as c:
        statuses = [(await _token_login(c, "pt_" + "Z" * 32)).status_code
                    for _ in range(12)]
    assert statuses[:5] == [401] * 5 and set(statuses[5:]) == {429}
    assert await _rate_limit_rows(pool) == [{"endpoint": "token_login"}]


@pytest.mark.asyncio
async def test_ipv6_rotation_inside_a_64_shares_one_login_budget(pool, web_app):
    statuses = []
    for i in range(7):
        async with _client(web_app, f"2001:db8:5:6::{i + 1:x}") as c:
            statuses.append((await _token_login(c, "pt_" + "Y" * 32)).status_code)
    assert statuses[:5] == [401] * 5 and statuses[5:] == [429, 429]
    async with _client(web_app, "2001:db8:5:7::1") as c:   # another /64
        assert (await _token_login(c, "pt_" + "Y" * 32)).status_code == 401


# --- 1. enroll rotation keeps the lifetime -----------------------------------

async def _invitee(pool, expires_at):
    plaintext = generate_personal_token()
    async with pool.acquire() as conn:
        user = await create_user(conn, name="Inv", is_admin=False)
        await create_personal_token(conn, user_id=user["id"],
                                    token_hash=hash_token(plaintext),
                                    scope=Scope(permission="write"), label="default",
                                    expires_at=expires_at)
    return user, plaintext


async def _enroll(pool, client_factory, user, token, cred: bytes):
    async with client_factory() as c:
        assert (await _token_login(c, token)).status_code == 303
        assert (await c.post("/auth/passkey/enroll/begin")).status_code == 200
        csrf = c.cookies.get(CSRF_COOKIE)
        challenge = await _enroll_challenge(pool, user["id"])
        with patch("ocellio.web.onboarding.webauthn.verify_registration_response",
                   return_value=_fake_registration(cred)):
            fin = await c.post("/auth/passkey/enroll/finish",
                               json=_enroll_finish_body(challenge, cred),
                               headers={"X-CSRF-Token": csrf})
    assert fin.status_code == 200, fin.text
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT expires_at FROM personal_tokens WHERE token_hash = $1",
            hash_token(fin.json()["newToken"]))


@pytest.mark.asyncio
async def test_enroll_rotation_keeps_an_invitation_expiry(pool, client_factory):
    ends = datetime.now(timezone.utc) + timedelta(days=7)
    user, token = await _invitee(pool, ends)
    got = await _enroll(pool, client_factory, user, token, b"hardening-cred-1")
    assert got is not None and abs((got - ends).total_seconds()) < 1


@pytest.mark.asyncio
async def test_enroll_rotation_of_a_token_without_expiry_stays_without(pool, client_factory):
    user, token = await _invitee(pool, None)
    assert await _enroll(pool, client_factory, user, token, b"hardening-cred-2") is None


@pytest.fixture
def client_factory(web_app):
    def _make():
        return httpx.AsyncClient(transport=ASGITransport(app=web_app),
                                 base_url="https://testserver", follow_redirects=False)
    return _make


@pytest.fixture
async def web_app(pool):
    from ocellio.api import create_app
    from ocellio.embed.client import StubEmbedder
    app = create_app()
    app.state.pool = pool
    app.state.embedder = StubEmbedder()
    return app
