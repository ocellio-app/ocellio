"""Puls v3 B6 (a43): event, source, validity and rationale of a row
in the edge explorer (spec §5.4, expanded).

Through the real write paths: an edge revert writes a revert event with
caused_by and no edge_invalidated; a merge ends duplicate edges without an
edge event (last_event_seq = node_merged, one end is the tombstone); the
curator rationale hangs on the generating event via proposals.payload.applied_event_id,
the explanation text (explain) only for admins.
"""
from __future__ import annotations

from uuid import UUID

import pytest

from ocellio.core.edges import create_edge, invalidate_edge
from ocellio.core.merge import merge_nodes
from ocellio.core.revert import revert_event
from ocellio.curator import apply as curator_apply
from ocellio.curator import proposals as curator_proposals
from ocellio.domain.events import CreateEdge
from ocellio.web.edge_data import edge_explorer


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin German wording (task 06b09311); English is covered by the catalog."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)



async def _scene(seed_node, seed_edge) -> dict[str, str]:
    ids = {"P": await seed_node(kind="project", title="Alpha"),
           "Q": await seed_node(kind="project", title="Beta")}
    for key, proj in (("p1", "P"), ("p2", "P"), ("q1", "Q")):
        ids[key] = await seed_node(kind="task", title=f"Task {key}")
        await seed_edge(ids[key], ids[proj], label="part_of")
    return ids


async def _link(pool, src: str, dst: str, *, actor: str = "laptop-agent",
                source: str = "agent", label: str = "mentions") -> str:
    edge = await create_edge(pool, CreateEdge(src_id=UUID(src), dst_id=UUID(dst),
                                              label=label, context="dev"),
                             actor, source)
    return str(edge["id"])


async def _row(pool, pid: str, eid: str, **kw) -> dict:
    async with pool.acquire() as conn:
        res = await edge_explorer(conn, pid, **kw)
    return next(r for r in res["rows"] if r["id"] == eid)


async def _created_event(pool, eid: str):
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT id, seq FROM events WHERE target_id = $1::uuid "
            "AND event_type = 'edge_created'", eid)


@pytest.mark.asyncio
async def test_event_source_and_validity_of_an_active_edge(pool, seed_node, seed_edge):
    ids = await _scene(seed_node, seed_edge)
    eid = await _link(pool, ids["p1"], ids["q1"])
    created = await _created_event(pool, eid)
    row = await _row(pool, ids["P"], eid)
    assert (row["event_type"], row["seq"]) == ("edge_created", created["seq"])
    assert row["end_event"] is None and row["is_invalid"] is False
    assert row["source_detail"] == "MCP"
    assert row["valid_label"].startswith("seit ")
    assert row["actor_label"] == "laptop-agent"
    assert row["reason"] == "vom Agenten gesetzt"
    assert row["as_of_href"].startswith("/graph?as_of=") and "%2B00%3A00" in row["as_of_href"]
    assert row["as_of_href"].endswith(f"&focus={ids['p1']}")


@pytest.mark.asyncio
async def test_manual_and_github_reasons(pool, seed_node, seed_edge, seed_user):
    ids = await _scene(seed_node, seed_edge)
    uid = await seed_user()
    manual = await _link(pool, ids["p1"], ids["p2"], actor=str(uid))
    trailer = await _link(pool, ids["p2"], ids["q1"], actor="github", source="github")
    row = await _row(pool, ids["P"], manual)
    # Acceptance a43, question 4: source agent under a user token is an agent.
    assert row["reason"] == "vom Agenten gesetzt" and row["actor_label"] == "Human"
    row = await _row(pool, ids["P"], trailer)
    assert row["reason"] == "Commit-Trailer aufgelöst"
    assert row["actor_label"] == "GitHub" and row["source_detail"] == "GitHub"


@pytest.mark.asyncio
async def test_reverted_edge_is_grey_with_revert_event(pool, seed_node, seed_edge):
    ids = await _scene(seed_node, seed_edge)
    eid = await _link(pool, ids["p1"], ids["q1"])
    created = await _created_event(pool, eid)
    await revert_event(pool, created["id"], "a1")
    async with pool.acquire() as conn:
        rev = await conn.fetchrow(
            "SELECT seq, caused_by FROM events WHERE event_type = 'revert' "
            "AND target_id = $1::uuid", eid)
        assert await conn.fetchval(
            "SELECT count(*) FROM events WHERE event_type = 'edge_invalidated'") == 0
    assert rev["caused_by"] == created["id"]
    row = await _row(pool, ids["P"], eid)
    assert row["is_invalid"] is True
    assert row["end_event"] == {"type": "revert", "seq": rev["seq"]}
    assert row["valid_label"].endswith("(widerrufen)") and " – " in row["valid_label"]
    assert row["reason"] == "rückgängig gemacht — vom Agenten gesetzt"
    assert (row["event_type"], row["seq"]) == ("edge_created", created["seq"])


@pytest.mark.asyncio
async def test_invalidated_edge(pool, seed_node, seed_edge):
    ids = await _scene(seed_node, seed_edge)
    eid = await _link(pool, ids["p1"], ids["p2"])
    await invalidate_edge(pool, UUID(eid), "a1")
    row = await _row(pool, ids["P"], eid)
    assert row["is_invalid"] is True and row["end_event"]["type"] == "edge_invalidated"
    assert row["reason"] == "widerrufen — vom Agenten gesetzt"


@pytest.mark.asyncio
async def test_merge_ended_duplicate_has_a_tombstone_end(pool, seed_node, seed_edge):
    ids = await _scene(seed_node, seed_edge)
    keep = await seed_node(kind="concept", title="Behalten")
    gone = await seed_node(kind="concept", title="Doppelt")
    await _link(pool, ids["p1"], keep)
    dup = await _link(pool, ids["p1"], gone)          # same signature after the merge
    await merge_nodes(pool, into_id=UUID(keep), from_id=UUID(gone), actor="a1")
    async with pool.acquire() as conn:
        merged_seq = await conn.fetchval(
            "SELECT seq FROM events WHERE event_type = 'node_merged'")
        assert await conn.fetchval(
            "SELECT last_event_seq FROM edges WHERE id = $1::uuid", dup) == merged_seq
    row = await _row(pool, ids["P"], dup)
    assert row["is_invalid"] is True
    assert row["end_event"] == {"type": "node_merged", "seq": merged_seq}
    assert row["reason"] == "beim Zusammenführen entfernt — vom Agenten gesetzt"
    assert row["valid_label"].endswith("(entfernt)")
    dst = row["dst"]
    assert dst["id"] == gone and dst["title"] == "Doppelt" and dst["tombstone"] is True
    assert dst["href"] == f"/entities/{keep}"          # link to the merge target
    assert dst["merged_into_title"] == "Behalten"


async def _curator_link(pool, src: str, dst: str, *, status: str, confidence: float):
    prop = await curator_proposals.create_proposal(
        pool, action_type="link",
        payload={"src_id": src, "dst_id": dst, "label": "mentions"},
        confidence=confidence, proposed_by="curator:linker", target_refs=[src, dst],
        context="dev", rationale="Embedding-Band")
    decided_by = "curator" if status == "auto_applied" else "owner"
    applied = await curator_apply.apply_proposal(pool, prop, decided_by=decided_by,
                                                 status=status)
    async with pool.acquire() as conn:
        eid = await conn.fetchval(
            "SELECT target_id::text FROM events WHERE id = $1::uuid",
            applied["payload"]["applied_event_id"])
    return applied, eid


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_curator_reason_approved_and_auto_applied(pool, seed_node, seed_edge):
    ids = await _scene(seed_node, seed_edge)
    _, approved = await _curator_link(pool, ids["p1"], ids["q1"], status="approved",
                                      confidence=0.91)
    _, auto = await _curator_link(pool, ids["p2"], ids["q1"], status="auto_applied",
                                  confidence=0.85)
    row = await _row(pool, ids["P"], approved)
    assert row["reason"] == "Kurator · 91 % · bestätigt"
    assert row["source_detail"] == "Kurator · Link-Vorschlag"
    row = await _row(pool, ids["P"], auto)
    assert row["reason"] == "Kurator · 85 % · automatisch"
    assert row["actor_label"] == "Kurator"


@pytest.mark.asyncio
async def test_explain_text_only_for_admins(pool, seed_node, seed_edge):
    ids = await _scene(seed_node, seed_edge)
    _, eid = await _curator_link(pool, ids["p1"], ids["q1"], status="approved",
                                 confidence=0.91)
    admin = await _row(pool, ids["P"], eid, is_admin=True)
    member = await _row(pool, ids["P"], eid, is_admin=False)
    assert "hängen inhaltlich zusammen (91 %)" in admin["reason"]
    assert "Task p1" in admin["reason"] and "Task q1" in admin["reason"]
    assert admin["reason"].endswith("Bestätigt.")
    assert "hängen inhaltlich zusammen" not in member["reason"]


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_reverted_curator_link(pool, seed_node, seed_edge):
    ids = await _scene(seed_node, seed_edge)
    applied, eid = await _curator_link(pool, ids["p1"], ids["q1"], status="auto_applied",
                                       confidence=0.88)
    await curator_apply.revert_proposal(pool, applied, actor="owner")
    row = await _row(pool, ids["P"], eid)
    assert row["is_invalid"] is True and row["end_event"]["type"] == "revert"
    assert row["reason"] == "rückgängig gemacht — Kurator · 88 % · zurückgenommen"


@pytest.mark.asyncio
async def test_tombstone_counts_with_its_merge_target(pool, seed_node, seed_edge):
    """The only project end is the tombstone: its part_of edge was ended by the
    merge (duplicate of the target's part_of). The ended edge still belongs
    to the project — via the merge target."""
    ids = await _scene(seed_node, seed_edge)
    keep = await seed_node(kind="concept", title="Behalten")
    gone = await seed_node(kind="concept", title="Doppelt")
    for node in (keep, gone):
        await _link(pool, node, ids["P"], label="part_of")
    await _link(pool, ids["q1"], keep)
    dup = await _link(pool, ids["q1"], gone)
    await merge_nodes(pool, into_id=UUID(keep), from_id=UUID(gone), actor="a1")
    row = await _row(pool, ids["P"], dup)
    assert row["dst"]["tombstone"] is True and row["dst"]["href"] == f"/entities/{keep}"
    assert row["cross"] is True and row["cross_side"] == "src"
    assert row["cross_project"]["title"] == "Beta"
