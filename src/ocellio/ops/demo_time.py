"""
ocellio.ops.demo_time — virtual clock + deterministic ids for the demo seed.

The demo seed writes through the real core functions (create_node_with_edges,
create_edge, invalidate_edge, revert_event, merge via apply_proposal, the
GitHub push handler …) so events, nodes and edges stay consistent. Those
functions stamp rows with now() and mint UUIDv7 ids from the wall clock, which
makes a seed neither backdated nor reproducible. This module fixes both:

- DemoClock.mint() replaces uuid7() while the seed runs (minted_ids): every id
  is a valid UUIDv7 whose timestamp is the VIRTUAL instant of the operation and
  whose random bits come from a seeded RNG. Same seed + same now -> same ids,
  so project colours (UUID.int % 5), URLs and screenshots are reproducible.
  The clock records id -> instant for every id it mints.
- rebase_timestamps() then rewrites events.created_at from that record and
  derives the projection timestamps from the events exactly like
  ops/rebuild.py replays them (created_at of node_created / edge_created,
  updated_at / valid_to from the event at last_event_seq). The live projection
  therefore equals a rebuild from the event log (tests/test_demo_seed.py).
"""
from __future__ import annotations

import random
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from uuid import UUID

import asyncpg

import ocellio.domain.ids as _ids


class DemoClock:
    """Monotonic virtual clock that mints UUIDv7 ids for its current instant."""

    def __init__(self, rng: random.Random, start: datetime) -> None:
        if start.tzinfo is None:
            raise ValueError("DemoClock needs an aware datetime")
        self._rng = rng
        self._now = start
        self._last_ms = -1
        self._seq = 0
        self.stamps: dict[UUID, datetime] = {}

    @property
    def now(self) -> datetime:
        return self._now

    def set(self, instant: datetime) -> None:
        """Move the clock forward. Going back would break the seq == time
        order the event log relies on, so it fails loudly."""
        if instant < self._now:
            raise ValueError(f"demo clock cannot go back: {instant} < {self._now}")
        self._now = instant

    def mint(self) -> UUID:
        """UUIDv7 (RFC 9562): 48-bit unix ms, version 7, 12-bit sequence within
        the millisecond (keeps ids minted in one op sortable), variant 10,
        62 seeded random bits."""
        ms = int(self._now.timestamp() * 1000)
        if ms == self._last_ms:
            self._seq += 1
            if self._seq > 0xFFF:
                raise RuntimeError("more than 4096 ids in one virtual millisecond")
        else:
            self._last_ms, self._seq = ms, 0
        value = ((ms & ((1 << 48) - 1)) << 80) | (0x7 << 76) | (self._seq << 64) \
            | (0b10 << 62) | self._rng.getrandbits(62)
        uid = UUID(int=value)
        self.stamps[uid] = self._now
        return uid


@contextmanager
def minted_ids(clock: DemoClock) -> Iterator[None]:
    """Route ocellio.domain.ids.new_id() through the demo clock. new_id looks
    uuid7 up in its module globals on every call, so this one patch covers
    every writer (core, curator, hooks) no matter how it imported new_id."""
    original = _ids.uuid7
    _ids.uuid7 = clock.mint
    try:
        yield
    finally:
        _ids.uuid7 = original


async def rebase_timestamps(conn: asyncpg.Connection, clock: DemoClock, *,
                            proposal_decided: dict[UUID, datetime],
                            push_received: dict[str, datetime],
                            users_created: datetime) -> None:
    """Backdate everything the seed wrote to its virtual instants. Runs in the
    caller's transaction. Every event must carry a minted id — an event the
    clock did not mint would keep a wall-clock time, so that fails loudly."""
    ids = list(clock.stamps)
    stamps = [clock.stamps[i] for i in ids]
    unmapped = await conn.fetchval(
        "SELECT count(*) FROM events WHERE NOT (id = ANY($1::uuid[]))", ids)
    if unmapped:
        raise RuntimeError(f"{unmapped} events were not minted by the demo clock")
    await conn.execute(
        "UPDATE events e SET created_at = m.ts "
        "FROM unnest($1::uuid[], $2::timestamptz[]) AS m(id, ts) WHERE e.id = m.id",
        ids, stamps)
    # Projection = replay semantics of ops/rebuild.py (B4: every temporal
    # column is bound to the original event timestamp).
    await conn.execute(
        "UPDATE nodes n SET created_at = c.created_at FROM events c "
        "WHERE c.target = 'node' AND c.event_type = 'node_created' "
        "AND c.target_id = n.id")
    await conn.execute(
        "UPDATE nodes n SET updated_at = l.created_at FROM events l "
        "WHERE l.seq = n.last_event_seq")
    await conn.execute(
        "UPDATE edges g SET valid_from = c.created_at, created_at = c.created_at "
        "FROM events c WHERE c.target = 'edge' AND c.event_type = 'edge_created' "
        "AND c.target_id = g.id")
    await conn.execute(
        "UPDATE edges g SET valid_to = l.created_at FROM events l "
        "WHERE l.seq = g.last_event_seq AND g.valid_to IS NOT NULL")
    await conn.execute(
        "UPDATE proposals p SET created_at = m.ts "
        "FROM unnest($1::uuid[], $2::timestamptz[]) AS m(id, ts) WHERE p.id = m.id",
        ids, stamps)
    decided = list(proposal_decided)
    await conn.execute(
        "UPDATE proposals p SET decided_at = m.ts "
        "FROM unnest($1::uuid[], $2::timestamptz[]) AS m(id, ts) "
        "WHERE p.id = m.id AND p.decided_at IS NOT NULL",
        decided, [proposal_decided[i] for i in decided])
    deliveries = list(push_received)
    await conn.execute(
        "UPDATE github_pushes p SET received_at = m.ts "
        "FROM unnest($1::text[], $2::timestamptz[]) AS m(d, ts) WHERE p.delivery_id = m.d",
        deliveries, [push_received[d] for d in deliveries])
    await conn.execute(
        "UPDATE github_repos r SET last_push_at = x.ts, added_at = x.first "
        "FROM (SELECT repo, max(received_at) AS ts, min(received_at) AS first "
        "      FROM github_pushes GROUP BY repo) x WHERE r.full_name = x.repo")
    await conn.execute(
        "UPDATE github_installations SET created_at = $1, updated_at = $1", users_created)
    await conn.execute(
        "UPDATE github_app SET created_at = $1, updated_at = $1, ping_received_at = $1",
        users_created)
    await conn.execute(
        "UPDATE users SET created_at = $1, updated_at = $1", users_created)
    # Registry/contexts: first/last observation = first/last row using the value.
    await conn.execute(
        "UPDATE schema_registry r SET first_seen = s.f, last_seen = s.l "
        "FROM (SELECT kind AS name, min(created_at) AS f, max(created_at) AS l "
        "      FROM nodes WHERE kind IS NOT NULL GROUP BY kind) s "
        "WHERE r.scope = 'kind' AND r.name = s.name")
    await conn.execute(
        "UPDATE schema_registry r SET first_seen = s.f, last_seen = s.l "
        "FROM (SELECT label AS name, min(created_at) AS f, max(created_at) AS l "
        "      FROM edges GROUP BY label) s "
        "WHERE r.scope = 'relation' AND r.name = s.name")
    await conn.execute(
        "UPDATE contexts c SET created_at = s.f "
        "FROM (SELECT context, min(created_at) AS f FROM nodes GROUP BY context) s "
        "WHERE c.name = s.context")


async def assert_nothing_after(conn: asyncpg.Connection, now: datetime) -> None:
    """Guard for the rebase: no seeded row may lie after the seed's `now`
    (a missed column would otherwise show up as 'in der Zukunft')."""
    checks = {
        "events": "SELECT count(*) FROM events WHERE created_at > $1",
        "nodes": "SELECT count(*) FROM nodes WHERE created_at > $1 OR updated_at > $1",
        "edges": "SELECT count(*) FROM edges WHERE valid_from > $1 OR created_at > $1 "
                 "OR valid_to > $1",
        "proposals": "SELECT count(*) FROM proposals WHERE created_at > $1 "
                     "OR decided_at > $1",
        "github_pushes": "SELECT count(*) FROM github_pushes WHERE received_at > $1",
        "github_app": "SELECT count(*) FROM github_app WHERE created_at > $1 "
                      "OR updated_at > $1 OR ping_received_at > $1",
        "schema_registry": "SELECT count(*) FROM schema_registry WHERE last_seen > $1",
    }
    late = {t: n for t, q in checks.items() if (n := await conn.fetchval(q, now))}
    if late:
        raise RuntimeError(f"seeded rows after now={now.isoformat()}: {late}")
