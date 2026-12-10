"""Plan H3 (Puls v3, a43): project_clusters loads only the events of the
sparkline window, not the whole history of all visible nodes.

The event query feeds two things: the 14-day sparkline and last_change.
For last_change an older event is superfluous — every node event sets
updated_at to at least its own timestamp (create/update/archive/
merge/revert), so the maximum of the members' updated_at covers it. The
result stays the same, only the number of rows read drops.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from ocellio.web.ledger_data import project_clusters


class _CountingConn:
    """Forwards to the real connection and remembers per fetch the SQL
    and the number of rows delivered."""

    def __init__(self, conn):
        self._conn = conn
        self.fetched: list[tuple[str, int]] = []

    async def fetch(self, sql, *args):
        rows = await self._conn.fetch(sql, *args)
        self.fetched.append((sql, len(rows)))
        return rows

    async def fetchval(self, sql, *args):
        return await self._conn.fetchval(sql, *args)


async def _project_with_history(pool, seed_node, seed_edge, seed_event, *, old: int):
    proj = await seed_node(kind="project", title="Alpha")
    doc = await seed_node(kind="document", title="Doku")
    await seed_edge(doc, proj, label="part_of")
    async with pool.acquire() as conn:
        now = await conn.fetchval("SELECT now()")
    for i in range(old):
        await seed_event(doc, event_type="node_updated",
                         created_at=now - timedelta(days=40 + i))
    await seed_event(doc, event_type="node_updated", created_at=now - timedelta(hours=1))
    return proj, now


@pytest.mark.asyncio
async def test_event_query_reads_only_the_sparkline_window(
        pool, seed_node, seed_edge, seed_event):
    await _project_with_history(pool, seed_node, seed_edge, seed_event, old=30)
    async with pool.acquire() as conn:
        spy = _CountingConn(conn)
        rows = await project_clusters(spy)
    event_reads = [n for sql, n in spy.fetched if "FROM events" in sql]
    assert event_reads == [1]                     # only the event in the window
    alpha = next(r for r in rows if r["name"] == "Alpha")
    assert sum(alpha["sparkline"]) == 1


@pytest.mark.asyncio
async def test_last_change_is_unchanged_by_the_window(
        pool, seed_node, seed_edge, seed_event):
    """A project without an event in the window keeps last_change from the updated_at
    of its members — the old events contributed nothing to it."""
    proj = await seed_node(kind="project", title="Still")
    doc = await seed_node(kind="document", title="Alt")
    await seed_edge(doc, proj, label="part_of")
    async with pool.acquire() as conn:
        now = await conn.fetchval("SELECT now()")
        await conn.execute("UPDATE nodes SET updated_at = $1 WHERE id = $2::uuid",
                           now - timedelta(days=30), doc)
    await seed_event(doc, event_type="node_updated", created_at=now - timedelta(days=30))
    async with pool.acquire() as conn:
        rows = await project_clusters(conn)
    still = next(r for r in rows if r["name"] == "Still")
    assert still["last_change"] == now - timedelta(days=30)
    assert still["sparkline"] == [0] * 14
