"""a52: HSTS and nosniff on every response, not only on rendered pages.

The readiness review (2026-10-13) found /health, /.well-known, /mcp and /admin/*
without Strict-Transport-Security; apply_security_headers() only ran in render().
"""
from __future__ import annotations

import pytest

from ocellio.settings import settings
from ocellio.web.security import HSTS_DEFAULT_MAX_AGE, hsts_max_age

ONE_YEAR = f"max-age={HSTS_DEFAULT_MAX_AGE}"


@pytest.fixture
def https_origin(monkeypatch):
    monkeypatch.setattr(settings, "rp_origin", "https://ocellio.example.org")
    monkeypatch.setattr(settings, "hsts_max_age", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path", [
    ("GET", "/ping"),
    ("GET", "/health"),
    ("GET", "/.well-known/oauth-authorization-server"),
    ("GET", "/admin/backup"),          # 401 from the app, still hardened
    ("GET", "/login"),
    ("OPTIONS", "/mcp"),               # CORS preflight short-circuits in its own middleware
])
async def test_every_response_carries_hsts_and_nosniff(https_origin, client_factory,
                                                      method, path):
    async with client_factory() as c:
        r = await c.request(method, path, headers={"Origin": "https://claude.ai"})
    assert r.headers.get("strict-transport-security") == ONE_YEAR
    assert r.headers.get("x-content-type-options") == "nosniff"
    # set once, never duplicated next to a route's own header
    assert r.headers.get_list("x-content-type-options") == ["nosniff"]


@pytest.mark.asyncio
async def test_http_origin_gets_no_hsts(monkeypatch, client_factory):
    monkeypatch.setattr(settings, "rp_origin", "http://localhost:8080")
    monkeypatch.setattr(settings, "hsts_max_age", None)
    async with client_factory() as c:
        r = await c.get("/ping")
    assert "strict-transport-security" not in r.headers
    assert r.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("configured,origin,expected", [
    (None, "https://ocellio.example.org", HSTS_DEFAULT_MAX_AGE),
    (None, "http://localhost:8080", 0),
    (0, "https://ocellio.example.org", 0),           # explicit off wins
    (300, "https://ocellio.example.org", 300),       # explicit value wins
    (-5, "https://ocellio.example.org", 0),
])
def test_hsts_max_age_resolution(monkeypatch, configured, origin, expected):
    monkeypatch.setattr(settings, "rp_origin", origin)
    monkeypatch.setattr(settings, "hsts_max_age", configured)
    assert hsts_max_age() == expected


@pytest.mark.asyncio
async def test_hsts_off_sends_no_header(https_origin, monkeypatch, client_factory):
    monkeypatch.setattr(settings, "hsts_max_age", 0)
    async with client_factory() as c:
        r = await c.get("/health")
    assert "strict-transport-security" not in r.headers
