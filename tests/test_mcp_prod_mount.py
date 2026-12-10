"""a48 pre-merge review: the REAL production lifespan mounts the guarded /mcp.

tests/mcp/test_auth_failure_audit.py builds the stack via guard.wrap_mcp_app;
this test proves api._lifespan really mounts that stack: a token-less POST to
/mcp gets the RFC 9728 challenge AND leaves a failed-sign-in row, and the
per-IP limit answers 429.
"""
from __future__ import annotations

import json

import httpx
import pytest
from httpx import ASGITransport

from ocellio import api
from ocellio.auth.rate_limit import InProcessRateLimiter, ReportThrottle
from ocellio.mcp import guard
from ocellio.settings import settings
CF_EDGE = "162.158.0.10"   # inside Cloudflare's 162.158.0.0/15 (client_ip)


@pytest.fixture
def prod_settings(pg_dsn, monkeypatch):
    """Point the production lifespan at the test database, without sidecar
    and without admin bootstrap (same setup as test_startup_scope_backfill)."""
    monkeypatch.setattr(settings, "database_url", pg_dsn)
    monkeypatch.setattr(settings, "stub_sidecar", True)
    monkeypatch.setattr(settings, "admin_token_hash", "")
    monkeypatch.setattr(guard, "_MCP_LIMIT", InProcessRateLimiter(2, 60, count_blocked=False))
    monkeypatch.setattr(guard, "_MCP_REPORT", ReportThrottle(60))


async def test_production_mount_audits_and_limits_mcp(pool, prod_settings):
    app = api.create_app()
    async with api._lifespan(app):
        async with httpx.AsyncClient(transport=ASGITransport(app=app, client=(CF_EDGE, 443)),
                                     base_url="https://testserver",
                                     headers={"CF-Connecting-IP": "203.0.113.50"}) as c:
            statuses = [(await c.post("/mcp/", json={})).status_code for _ in range(3)]
            other = await c.post("/mcp/", json={}, headers={"CF-Connecting-IP": "203.0.113.51"})
    assert statuses == [401, 401, 429]
    assert other.status_code == 401  # another client keeps its own budget
    assert "resource_metadata" in other.headers.get("www-authenticate", "")
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT event_type, ip::text AS ip, detail FROM auth_events "
            "WHERE source = 'mcp' ORDER BY seq")
    kinds = [(r["event_type"], json.loads(r["detail"]).get("reason")) for r in rows]
    assert kinds.count(("mcp_request", "missing_bearer")) == 3
    assert [r for r in kinds if r[0] == "rate_limit_hit"] == [("rate_limit_hit", None)]
