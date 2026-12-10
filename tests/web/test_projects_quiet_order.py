"""Project list "Sorted by movement" (a43 review): projects with events in the
window sit like the pulse tiles (events desc, then title); quiet projects
after them by their last movement (``last_change`` desc) like the v2 list —
not alphabetically just because their window count is 0.
"""
from __future__ import annotations

import re
from datetime import timedelta

import pytest

from ocellio.auth.sessions import COOKIE_NAME


async def _member(seed_node, seed_edge, proj, title):
    nid = await seed_node(kind="note", title=title)
    await seed_edge(nid, proj, label="part_of")
    return nid


@pytest.mark.asyncio
async def test_quiet_projects_follow_their_last_movement(
        pool, client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    uralt = await seed_node(kind="project", title="Aaa uralt")
    neulich = await seed_node(kind="project", title="Zzz neulich")
    aktiv = await seed_node(kind="project", title="Mmm aktiv")
    a1 = await _member(seed_node, seed_edge, uralt, "A1")
    z1 = await _member(seed_node, seed_edge, neulich, "Z1")
    m1 = await _member(seed_node, seed_edge, aktiv, "M1")
    await seed_event(m1, event_type="node_updated", actor="a1")
    async with pool.acquire() as conn:
        now = await conn.fetchval("SELECT now()")
        for nid, days in ((a1, 700), (z1, 15)):
            await conn.execute("UPDATE nodes SET updated_at = $1 WHERE id = $2::uuid",
                               now - timedelta(days=days), nid)
        # Project node itself without a fresh updated_at (otherwise the seed would count).
        await conn.execute("UPDATE nodes SET updated_at = $1 WHERE id = ANY($2::uuid[])",
                           now - timedelta(days=800), [uralt, neulich])
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/projects")
    order = re.findall(r'<b class="pl-title"[^>]*>([^<]+)</b>', r.text)
    assert order == ["Mmm aktiv", "Zzz neulich", "Aaa uralt"]
