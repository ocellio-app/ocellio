"""a48, task 06aca122 (D07): /api/search is rate-limited per signed-in user.

The ⌘K palette is the only caller; each request runs a hybrid search with an
embedding. Past the limit the endpoint answers 429 JSON and logs one
rate_limit_hit per window; another user keeps their own budget.
"""
from __future__ import annotations

import json

import pytest

from ocellio.auth.rate_limit import InProcessRateLimiter, ReportThrottle
from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web import api as web_api


@pytest.fixture
def small_search_limit(monkeypatch):
    monkeypatch.setattr(web_api, "_SEARCH_LIMIT", InProcessRateLimiter(2, 60))
    monkeypatch.setattr(web_api, "_SEARCH_REPORT", ReportThrottle(60))


@pytest.mark.asyncio
async def test_search_api_is_rate_limited_per_user(pool, client_factory, seed_user,
                                                   mint_session, small_search_limit):
    alice = await seed_user()
    bob = await seed_user()
    async with client_factory({COOKIE_NAME: await mint_session(alice)}) as c:
        statuses = [(await c.get("/api/search", params={"q": "pgvector"})).status_code
                    for _ in range(4)]
        limited = await c.get("/api/search", params={"q": "pgvector"})
    async with client_factory({COOKIE_NAME: await mint_session(bob)}) as c:
        other = await c.get("/api/search", params={"q": "pgvector"})
    assert statuses == [200, 200, 429, 429]
    assert limited.status_code == 429
    assert limited.json() == {"error": "rate_limited"}
    assert "Content-Security-Policy" in limited.headers
    assert other.status_code == 200
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT user_id, source, outcome, detail FROM auth_events "
            "WHERE event_type = 'rate_limit_hit'")
    assert len(rows) == 1
    assert str(rows[0]["user_id"]) == alice
    assert rows[0]["source"] == "web" and rows[0]["outcome"] == "failure"
    assert json.loads(rows[0]["detail"]) == {"endpoint": "api_search"}
