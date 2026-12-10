"""Equal timestamps (e.g. node + its part_of edge in one
transaction) are ordered stably by seq in resolve_events — newest insertion first.
Without a tie-breaker the order depended on the query plan: feed rows and
„Was zuletzt" changed between two runs on the same data (finding from the
a41 screenshot comparison: base against base repeat)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from ocellio.web.pulse_data import resolve_events


@pytest.mark.asyncio
async def test_same_timestamp_orders_by_seq_newest_first(pool, seed_node, seed_event):
    at = datetime.now(timezone.utc).replace(microsecond=0)
    nodes = [await seed_node(title=f"Gleichzeitig {i}") for i in range(6)]
    for n in nodes:
        await seed_event(n, event_type="node_created", actor="a1", created_at=at)
    async with pool.acquire() as conn:
        events, _ = await resolve_events(conn)
    titles = [e["title"] for e in events if e["title"].startswith("Gleichzeitig")]
    assert titles == [f"Gleichzeitig {i}" for i in reversed(range(6))]
