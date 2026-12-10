"""Graph v3 review a47: an as_of at the edge of the representable range must
not turn /api/graph into a 500. parse_as_of and Postgres accept
9999-12-31T23:59:59; the Berlin wall clock of that instant (+1 h) does not
exist, so the Stand label (timefmt) has none — the payload still answers,
the label falls back to None (the client then shows the ISO date)."""
from __future__ import annotations

import pytest

from ocellio.auth.sessions import COOKIE_NAME


@pytest.mark.asyncio
@pytest.mark.parametrize("as_of", ["9999-12-31T23:59:59", "9999-12-31T23:30:00+00:00"])
@pytest.mark.parametrize("ego", [False, True])
async def test_far_future_as_of_answers(client_factory, seed_user, mint_session, seed_node,
                                        seed_edge, as_of, ego):
    a = await seed_node(kind="concept", title="Anker")
    b = await seed_node(kind="note", title="Nachbar")
    await seed_edge(a, b, label="mentions")
    uid = await seed_user()
    params = {"as_of": as_of, "timeline": "1"} | ({"focus": a, "depth": "1"} if ego else {})
    async with client_factory({COOKIE_NAME: await mint_session(uid)}) as c:
        r = await c.get("/api/graph", params=params)
    assert r.status_code == 200, r.text[:200]
    data = r.json()
    assert data["meta"]["as_of"].startswith("9999-12-31T23:")
    assert data["meta"]["as_of_label"] is None
    assert {n["id"] for n in data["nodes"]} >= {a, b}
