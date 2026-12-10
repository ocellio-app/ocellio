"""Review a47: /api/graph/events fed the a46 history column of the graph.
Graph v3 replaced that column with „Was sich bewegt hat" (/api/graph/moved),
so the endpoint had no consumer left — and still listed node events with UTC
day buckets (against ADR N7). It is gone; this pins that no orphan endpoint
(and no untested event surface) comes back."""
from __future__ import annotations

import pytest

from ocellio.auth.sessions import COOKIE_NAME


@pytest.mark.asyncio
async def test_the_graph_history_endpoint_is_gone(client_factory, seed_user, mint_session):
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok}) as c:
        assert (await c.get("/api/graph/events")).status_code == 404
        assert (await c.get("/api/graph/moved")).status_code == 200
