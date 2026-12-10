"""Puls a38: the 14-day window of resolve_events must not fail on events
that the feed discards anyway.

Finding: ``resolve_events`` fetched ``ORDER BY created_at DESC LIMIT 500`` over ALL
events and only afterwards discarded commit-node events (node event on a commit, edge with
commit as source). Every GitHub push writes one node_created per commit
plus one edge_created per edge — a push flood thus displaced the
normal events from the window. The tests secure: pre-filter in SQL (precisely
on commit nodes, not on ``source``, never more than the loop), limit 5000,
``truncated`` flag, existing 2-tuple return unchanged (also after
copy/pickle)."""
from __future__ import annotations

import copy
import pickle
from datetime import datetime, timedelta

import asyncpg
import pytest
from uuid_extensions import uuid7

from ocellio.web import pulse_data
from ocellio.web.pulse_data import feed_facets, pulse_feed, resolve_events

_NORMAL = [f"Normal {i}" for i in range(1, 6)]


async def _db_now(pool: asyncpg.Pool) -> datetime:
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT now()")


async def _seed_normal(seed_node, seed_edge, seed_event, *, project: str,
                       at: datetime) -> list[str]:
    """Five normal task nodes (part_of project), each with one node_created at
    time ``at``, one minute apart (newest first: Normal 1)."""
    ids: list[str] = []
    for i, title in enumerate(_NORMAL):
        nid = await seed_node(kind="task", title=title)
        await seed_edge(nid, project, label="part_of")
        await seed_event(nid, event_type="node_created", actor="a1", source="agent",
                         created_at=at - timedelta(minutes=i))
        ids.append(nid)
    return ids


async def _seed_commit_flood(pool: asyncpg.Pool, *, target: str, n_commits: int,
                             at: datetime, source: str = "github") -> None:
    """``n_commits`` commit nodes, each with node_created AND edge_created
    (commit →implements→ target) — so 2·n events, all at time ``at``.
    Shape like hooks/github_push (payload src_id/dst_id as text)."""
    commits = [str(uuid7()) for _ in range(n_commits)]
    edges = [(str(uuid7()), c) for c in commits]
    async with pool.acquire() as conn:
        await conn.executemany(
            """INSERT INTO nodes (id, kind, title, body, properties, context,
                                  status, last_event_seq)
               VALUES ($1::uuid,'commit',$2,'','{}'::jsonb,'dev','active',0)""",
            [(c, f"feat: Flut {i}") for i, c in enumerate(commits)])
        await conn.executemany(
            """INSERT INTO edges (id, src_id, dst_id, label, properties, context,
                                  source, last_event_seq)
               VALUES ($1::uuid,$2::uuid,$3::uuid,'implements','{}'::jsonb,'dev',
                       'github',0)""",
            [(e, c, target) for e, c in edges])
        await conn.executemany(
            """INSERT INTO events (id, event_type, target, target_id, payload,
                                   context, actor, source, created_at)
               VALUES ($1::uuid,'node_created','node',$2::uuid,'{}'::jsonb,'dev',
                       'github',$3,$4)""",
            [(str(uuid7()), c, source, at) for c in commits])
        await conn.executemany(
            """INSERT INTO events (id, event_type, target, target_id, payload,
                                   context, actor, source, created_at)
               VALUES ($1::uuid,'edge_created','edge',$2::uuid,
                       jsonb_build_object('src_id',$3::text,'dst_id',$4::text,
                                          'label','implements'),
                       'dev','github',$5,$6)""",
            [(str(uuid7()), e, c, target, source, at) for e, c in edges])


@pytest.mark.asyncio
async def test_commit_flood_no_longer_cuts_the_window(pool, seed_node, seed_edge,
                                                      seed_event):
    """600 commit events (300 commit nodes × node + edge event, source github),
    younger than 5 normal events in the window: previously they consumed the LIMIT 500
    and the normal events were missing in feed AND facets — now all are there."""
    now = await _db_now(pool)
    proj = await seed_node(kind="project", title="ocellio")
    ids = await _seed_normal(seed_node, seed_edge, seed_event, project=proj,
                             at=now - timedelta(days=2))
    await _seed_commit_flood(pool, target=ids[0], n_commits=300,
                             at=now - timedelta(hours=1))
    async with pool.acquire() as conn:
        resolved = await resolve_events(conn)
        groups = await pulse_feed(conn, resolved=resolved)
        facets = await feed_facets(conn, resolved=resolved)
    events, projects = resolved
    assert [e["title"] for e in events] == _NORMAL          # newest first, no flood
    assert proj in projects
    feed_titles = {i["title"] for g in groups for i in g["items"]}
    assert feed_titles == set(_NORMAL)
    assert next(p for p in facets["projects"] if p["id"] == proj)["count"] == 5
    assert facets["total_count"] == 5
    assert resolved.truncated is False


@pytest.mark.asyncio
async def test_truncated_flags_only_a_real_limit_hit(pool, seed_node, seed_edge,
                                                     seed_event):
    """``truncated`` = the window had MORE usable events than the limit.
    Exactly as many as the limit → False; one more → True (newest stay).
    Return stays a 2-tuple (existing callers unpack unchanged)."""
    now = await _db_now(pool)
    proj = await seed_node(kind="project", title="ocellio")
    await _seed_normal(seed_node, seed_edge, seed_event, project=proj,
                       at=now - timedelta(days=1))
    async with pool.acquire() as conn:
        exact = await resolve_events(conn, limit=5)
        cut = await resolve_events(conn, limit=4)
        default = await resolve_events(conn)
    assert isinstance(exact, pulse_data.ResolvedEvents) and isinstance(exact, tuple)
    assert len(exact) == 2
    events, _ = exact
    assert len(events) == 5 and exact.truncated is False
    cut_events, _ = cut
    assert [e["title"] for e in cut_events] == _NORMAL[:4]
    assert cut.truncated is True
    assert default.truncated is False
    assert pulse_data.EVENT_LIMIT == 5000


@pytest.mark.asyncio
async def test_commit_events_of_any_source_do_not_count_against_the_limit(
        pool, seed_node, seed_edge, seed_event):
    """The pre-filter hits commit events PRECISELY (commit node as target or
    edge source), not via ``source``: commit events from another source
    (e.g. an agent archives/links a commit) also do not consume the limit.
    Conversely a github event on a non-commit stays in the feed."""
    now = await _db_now(pool)
    proj = await seed_node(kind="project", title="ocellio")
    ids = await _seed_normal(seed_node, seed_edge, seed_event, project=proj,
                             at=now - timedelta(days=3))
    await _seed_commit_flood(pool, target=ids[0], n_commits=20,
                             at=now - timedelta(hours=2))
    await _seed_commit_flood(pool, target=ids[1], n_commits=20,
                             at=now - timedelta(hours=1), source="agent")
    async with pool.acquire() as conn:
        resolved = await resolve_events(conn, limit=5)
    events, _ = resolved
    assert [e["title"] for e in events] == _NORMAL
    assert resolved.truncated is False
    gh = await seed_node(kind="task", title="Von GitHub berührt")
    await seed_event(gh, event_type="node_updated", actor="github", source="github")
    async with pool.acquire() as conn:
        events, _ = await resolve_events(conn)
    assert "Von GitHub berührt" in [e["title"] for e in events]


@pytest.mark.asyncio
async def test_feed_facets_pass_truncated_on(pool, seed_node, seed_edge, seed_event):
    """feed_facets passes on the flag of the shared resolution; a
    plain tuple (legacy caller) counts as not truncated."""
    now = await _db_now(pool)
    proj = await seed_node(kind="project", title="ocellio")
    await _seed_normal(seed_node, seed_edge, seed_event, project=proj,
                       at=now - timedelta(days=1))
    async with pool.acquire() as conn:
        cut = await resolve_events(conn, limit=2)
        full = await resolve_events(conn)
        f_cut = await feed_facets(conn, resolved=cut)
        f_full = await feed_facets(conn, resolved=full)
        f_plain = await feed_facets(conn, resolved=(full[0], full[1]))
        f_self = await feed_facets(conn)
    assert f_cut["truncated"] is True and f_cut["total_count"] == 2
    assert f_full["truncated"] is False
    assert f_plain["truncated"] is False
    assert f_self["truncated"] is False


@pytest.mark.asyncio
async def test_prefilter_keeps_edges_pointing_at_a_commit(pool, seed_node, seed_edge,
                                                          seed_event):
    """The pre-filter never excludes more than the loop: only commit as the
    SOURCE of an edge stands in for the push row. An edge WITH commit as target
    (e.g. an agent links a task to a commit) is shown by the loop —
    so SQL must not take it away either (it checks ``src_id``, never
    ``dst_id``). Mixed dataset with push flood, limit exactly exhausted."""
    now = await _db_now(pool)
    proj = await seed_node(kind="project", title="ocellio")
    ids = await _seed_normal(seed_node, seed_edge, seed_event, project=proj,
                             at=now - timedelta(days=1))
    await _seed_commit_flood(pool, target=ids[1], n_commits=3,
                             at=now - timedelta(hours=2))
    commit = await seed_node(kind="commit", title="feat: Ziel")
    edge = await seed_edge(ids[0], commit, label="mentions")
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO events (id, event_type, target, target_id, payload,
                                   context, actor, source, created_at)
               VALUES ($1::uuid,'edge_created','edge',$2::uuid,
                       jsonb_build_object('src_id',$3::text,'dst_id',$4::text,
                                          'label','mentions'),
                       'dev','a1','agent',$5)""",
            str(uuid7()), edge, ids[0], commit, now - timedelta(hours=1))
        resolved = await resolve_events(conn, limit=6)
    events, _ = resolved
    assert [e["title"] for e in events] == ["Normal 1 ↔ feat: Ziel", *_NORMAL]
    assert resolved.truncated is False


def test_resolved_events_survive_copy_and_pickle():
    """ResolvedEvents stays copyable and picklable (later caching, deepcopy):
    the tuple protocol would otherwise call ``cls.__new__(cls, tuple(self))`` without the
    keyword-only ``truncated`` and raise TypeError."""
    orig = pulse_data.ResolvedEvents([{"title": "A"}], {"p": "Projekt"},
                                     truncated=True)
    clones = [copy.copy(orig), copy.deepcopy(orig),
              pickle.loads(pickle.dumps(orig))]
    for clone in clones:
        assert isinstance(clone, pulse_data.ResolvedEvents)
        assert tuple(clone) == tuple(orig)
        assert clone.truncated is True
