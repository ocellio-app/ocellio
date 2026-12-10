"""Review a41, finding 1 (high): the cross badge of the neighbours in the feed expander
follows ADR N5 — cross means „project sets of both ends disjoint", not „the
neighbour's display project is elsewhere". The ego mode of /api/graph
therefore decides this on the server: every node carries
``cross_to_focus = proj_of.is_cross(focus, node)``; ``feedx.js`` reads only
this field. The global graph stays without the field (no focus)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web.graph_payload import add_focus_cross
from ocellio.web.project_sets import build_membership


async def _scene(pool, seed_node, seed_edge) -> dict[str, str]:
    """Entry N in A. Neighbours: M in A and B (B updated last → display
    project B), K only in B, T in sub-project SA of A, O without a project."""
    ids = {
        "A": await seed_node(kind="project", title="Alpha"),
        "B": await seed_node(kind="project", title="Beta"),
        "SA": await seed_node(kind="project", title="Alpha-Sub"),
        "N": await seed_node(kind="document", title="Eintrag"),
        "M": await seed_node(kind="note", title="In beiden"),
        "K": await seed_node(kind="note", title="Nur Beta"),
        "T": await seed_node(kind="task", title="Im Sub"),
        "O": await seed_node(kind="note", title="Lose"),
    }
    for src, dst in [("SA", "A"), ("N", "A"), ("M", "A"), ("M", "B"), ("K", "B"),
                     ("T", "SA")]:
        await seed_edge(ids[src], ids[dst], label="part_of")
    for peer in ("M", "K", "T", "O"):
        await seed_edge(ids["N"], ids[peer], label="mentions")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET updated_at = now() + interval '1 hour' "
                           "WHERE id = $1::uuid", ids["B"])
    return ids


@pytest.mark.asyncio
async def test_neighbour_sharing_a_project_is_not_cross(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    ids = await _scene(pool, seed_node, seed_edge)
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user())}) as c:
        data = (await c.get(f"/api/graph?focus={ids['N']}&depth=1&limit=12")).json()
    by_id = {n["id"]: n for n in data["nodes"]}
    # Precondition of the finding: M shows B as its display project …
    assert by_id[ids["M"]]["project_id"] == ids["B"]
    # … but shares A with the entry — not cross per ADR N5.
    assert by_id[ids["M"]]["cross_to_focus"] is False
    assert by_id[ids["K"]]["cross_to_focus"] is True
    assert by_id[ids["T"]]["cross_to_focus"] is False       # sub-project belongs to A
    assert by_id[ids["O"]]["cross_to_focus"] is False       # without a project never cross
    assert by_id[ids["N"]]["cross_to_focus"] is False       # the focus itself
    assert by_id[ids["A"]]["cross_to_focus"] is False       # the own project


@pytest.mark.asyncio
async def test_focus_without_project_marks_nothing_cross(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    ids = await _scene(pool, seed_node, seed_edge)
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user())}) as c:
        data = (await c.get(f"/api/graph?focus={ids['O']}&depth=1")).json()
    assert data["nodes"] and not any(n["cross_to_focus"] for n in data["nodes"])


@pytest.mark.asyncio
async def test_global_graph_carries_no_focus_field(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    await _scene(pool, seed_node, seed_edge)
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user())}) as c:
        data = (await c.get("/api/graph")).json()
    assert data["nodes"] and not any("cross_to_focus" in n for n in data["nodes"])


def test_siblings_and_parent_are_not_cross_pure():
    """ADR N5 plus addendum 5 as a pure function: a in S1, S1 and S2 under P —
    S2, its member and P are not cross to a, Q is."""
    t = datetime(2026, 9, 29, tzinfo=timezone.utc)
    projects = {k: {"title": k, "updated_at": t} for k in ("P", "S1", "S2", "Q")}
    visible = {k: {} for k in ("P", "S1", "S2", "Q", "a", "b", "c")}
    part_of = [{"src_id": "S1", "dst_id": "P"}, {"src_id": "S2", "dst_id": "P"},
               {"src_id": "a", "dst_id": "S1"}, {"src_id": "b", "dst_id": "S2"},
               {"src_id": "c", "dst_id": "Q"}]
    proj_of = build_membership(visible, projects, part_of)
    payload = {"nodes": [{"id": k} for k in ("a", "b", "c", "P", "S2", "Q", "x")]}
    add_focus_cross(payload, "a", proj_of=proj_of)
    assert {n["id"]: n["cross_to_focus"] for n in payload["nodes"]} == {
        "a": False, "b": False, "c": True, "P": False, "S2": False, "Q": True,
        "x": False}
