"""Reference resolution against project members (spec §6.3 step 5). Needs Docker (pool).

seed_node/seed_edge live in tests/web/conftest.py and are not visible here —
hence own SQL helpers (same insert pattern).
"""
from __future__ import annotations

from datetime import datetime, timezone

from uuid_extensions import uuid7

from ocellio.ingest.refs import RefResolution, resolve_refs

P = "06a2025f-03f1-7f4d-8000-42c05f873b26"     # project
T1 = "06a3405e-7e4c-70f4-8000-0000a8c4e5fd"    # Mitglied, Suffix a8c4e5fd
T2 = "06a3405e-7e4c-70f4-8000-1111a8c4e5fd"    # zweites Mitglied, gleicher 8er-Suffix
N1 = "06a3405e-7e4c-70f4-8000-2222bbbbbbbb"    # not a member
S1 = "06a3405e-7e4c-70f4-8000-3333cccccccc"    # Secret-Kind


async def _node(pool, *, node_id: str | None = None, kind: str = "task", title: str = "T",
                context: str = "dev", status: str = "active") -> str:
    nid = node_id or str(uuid7())
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO nodes (id, kind, title, body, properties, context, status,
                                  last_event_seq)
               VALUES ($1::uuid,$2,$3,'','{}'::jsonb,$4,$5,0)""",
            nid, kind, title, context, status)
    return nid


async def _part_of(pool, src: str, dst: str, *, valid_to: datetime | None = None) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO edges (id, src_id, dst_id, label, properties, context, valid_to,
                                  source, last_event_seq)
               VALUES ($1::uuid,$2::uuid,$3::uuid,'part_of','{}'::jsonb,'dev',$4,'test',0)""",
            str(uuid7()), src, dst, valid_to)


async def _project_with_member(pool) -> None:
    await _node(pool, node_id=P, kind="project", title="ocellio")
    await _node(pool, node_id=T1, title="Task 1")
    await _part_of(pool, T1, P)


async def _resolve(pool, tokens: list[str], *, project_id: str = P,
                   context: str = "dev") -> RefResolution:
    async with pool.acquire() as conn:
        return await resolve_refs(conn, project_id=project_id, context=context,
                                  tokens=tokens)


async def test_short_id_hits_project_member(pool):
    await _project_with_member(pool)
    res = await _resolve(pool, ["a8c4e5fd"])
    assert res.resolved == {"a8c4e5fd": T1}
    assert res.skipped == []


async def test_short_id_longer_suffix_and_hyphens_normalised(pool):
    await _project_with_member(pool)
    res = await _resolve(pool, ["8000-0000A8C4E5FD"])
    assert res.resolved == {"8000-0000a8c4e5fd": T1}
    assert res.skipped == []


async def test_short_id_non_member_is_unknown(pool):
    await _project_with_member(pool)
    await _node(pool, node_id=N1, title="Fremd")   # same context, no part_of edge
    res = await _resolve(pool, ["bbbbbbbb"])
    assert res.resolved == {}
    assert res.skipped == [("bbbbbbbb", "unknown")]


async def test_short_id_invalidated_edge_is_unknown(pool):
    await _node(pool, node_id=P, kind="project", title="ocellio")
    await _node(pool, node_id=T1, title="Task 1")
    await _part_of(pool, T1, P, valid_to=datetime.now(timezone.utc))
    res = await _resolve(pool, ["a8c4e5fd"])
    assert res.skipped == [("a8c4e5fd", "unknown")]


async def test_short_id_archived_member_is_unknown(pool):
    await _node(pool, node_id=P, kind="project", title="ocellio")
    await _node(pool, node_id=T1, title="Task 1", status="archived")
    await _part_of(pool, T1, P)
    res = await _resolve(pool, ["a8c4e5fd"])
    assert res.skipped == [("a8c4e5fd", "unknown")]


async def test_short_id_ambiguous_when_two_members_share_suffix(pool):
    await _project_with_member(pool)
    await _node(pool, node_id=T2, title="Task 2")
    await _part_of(pool, T2, P)
    res = await _resolve(pool, ["a8c4e5fd", "0000a8c4e5fd"])
    assert res.skipped == [("a8c4e5fd", "ambiguous")]
    assert res.resolved == {"0000a8c4e5fd": T1}


async def test_short_id_only_within_the_given_project(pool):
    await _project_with_member(pool)
    other = await _node(pool, kind="project", title="anderes Projekt")
    res = await _resolve(pool, ["a8c4e5fd"], project_id=other)
    assert res.skipped == [("a8c4e5fd", "unknown")]


async def test_short_id_other_context_is_unknown(pool):
    """Mirror of test_full_uuid_other_context_is_unknown: the short id does not resolve
    across the context boundary either, even if the node is a part_of member."""
    await _node(pool, node_id=P, kind="project", title="ocellio")
    await _node(pool, node_id=T1, title="Task 1", context="privat")
    await _part_of(pool, T1, P)
    res = await _resolve(pool, ["a8c4e5fd"])
    assert res.resolved == {}
    assert res.skipped == [("a8c4e5fd", "unknown")]


async def test_full_uuid_resolves_in_context_without_membership(pool):
    await _node(pool, node_id=P, kind="project", title="ocellio")
    await _node(pool, node_id=N1, title="Fremd")
    res = await _resolve(pool, [N1.upper(), N1.replace("-", "")])
    assert res.resolved == {N1: N1, N1.replace("-", ""): N1}
    assert res.skipped == []


async def test_full_uuid_other_context_is_unknown(pool):
    await _node(pool, node_id=P, kind="project", title="ocellio")
    await _node(pool, node_id=N1, title="Fremd", context="privat")
    res = await _resolve(pool, [N1])
    assert res.skipped == [(N1, "unknown")]


async def test_secret_kind_never_resolves(pool):
    await _project_with_member(pool)
    await _node(pool, node_id=S1, kind="secret", title="API-Key")
    await _part_of(pool, S1, P)
    res = await _resolve(pool, ["cccccccc", S1])
    assert res.resolved == {}
    assert res.skipped == [("cccccccc", "secret"), (S1, "secret")]


async def test_invalid_tokens(pool):
    await _project_with_member(pool)
    res = await _resolve(pool, ["xyz-not-hex", "abcdef1", "a" * 33, ""])
    assert res.resolved == {}
    assert res.skipped == [("xyz-not-hex", "invalid"), ("abcdef1", "invalid"),
                           ("a" * 33, "invalid")]


async def test_tokens_deduplicated_and_empty_list(pool):
    await _project_with_member(pool)
    assert await _resolve(pool, []) == RefResolution(resolved={}, skipped=[])
    res = await _resolve(pool, ["a8c4e5fd", "A8C4E5FD ", "a8c4e5fd"])
    assert res.resolved == {"a8c4e5fd": T1}
    assert res.skipped == []
