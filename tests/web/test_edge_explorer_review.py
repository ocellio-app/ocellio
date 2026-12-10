"""Edge explorer (B6), review a43: edge cases of the secret and cross rules.

- A tombstone that was merged into a secret does not betray the secret:
  its ended edges are neither listed nor counted, like edges with
  a secret end (otherwise "Note (merged)" stood there without a link —
  a hint of a hidden target). ``end_view`` never links a secret
  target anyway (safeguard behind the filter).
- ``part_of`` is structure, never cross (B5): a part_of edge onto a
  non-project node in another project carries no ⇄ badge under "All" —
  it is also missing under "Between projects".
"""
from __future__ import annotations

from uuid import UUID

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.core.edges import create_edge
from ocellio.core.merge import merge_nodes
from ocellio.domain.events import CreateEdge
from ocellio.web.edge_data import edge_explorer
from ocellio.web.edge_rows import end_view


async def _link(pool, src: str, dst: str, label: str = "mentions") -> str:
    e = await create_edge(pool, CreateEdge(src_id=UUID(src), dst_id=UUID(dst), label=label,
                                           context="dev"), "laptop", "agent")
    return str(e["id"])


@pytest.mark.asyncio
async def test_tombstone_merged_into_a_secret_is_neither_listed_nor_counted(
        pool, seed_node, seed_edge, client_factory, seed_user, mint_session):
    p = await seed_node(kind="project", title="Alpha")
    p1 = await seed_node(kind="task", title="Task p1")
    await seed_edge(p1, p, label="part_of")
    secret = await seed_node(kind="secret", title="Signing-Key Staging")
    note = await seed_node(kind="note", title="Notiz vorher")
    await _link(pool, p1, secret)
    await _link(pool, p1, note)
    await merge_nodes(pool, into_id=UUID(secret), from_id=UUID(note), actor="a1")
    async with pool.acquire() as conn:
        res = await edge_explorer(conn, p, is_admin=True)
    assert res["rows"] == [] and res["counts"] == {"alle": 0, "cross": 0, "neu": 0,
                                                     "curator": 0}
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get(f"/projects/{p}")
    assert r.status_code == 200
    assert "Notiz vorher" not in r.text and "zusammengeführt" not in r.text
    assert secret not in r.text and "Signing-Key" not in r.text


def test_end_view_never_links_a_secret_merge_target():
    end = end_view("n1", "Notiz vorher", "note",
                   merged_into={"id": "s1", "title": "Signing-Key", "secret": True})
    assert end["href"] is None and end["focus_id"] is None
    assert end["merged_into_title"] is None and "Signing-Key" not in repr(end)


@pytest.mark.asyncio
async def test_part_of_is_never_marked_cross(pool, seed_node, seed_edge):
    p = await seed_node(kind="project", title="Alpha")
    q = await seed_node(kind="project", title="Beta")
    p1 = await seed_node(kind="task", title="p1")
    q1 = await seed_node(kind="task", title="q1")
    epic = await seed_node(kind="task", title="Epic in Beta")
    for member, proj in ((p1, p), (q1, q), (epic, q)):
        await seed_edge(member, proj, label="part_of")
    struct = await seed_edge(p1, epic, label="part_of")
    link = await seed_edge(p1, q1, label="mentions")
    async with pool.acquire() as conn:
        alle = await edge_explorer(conn, p)
        cross = await edge_explorer(conn, p, mode="cross")
    marked = {r["id"] for r in alle["rows"] if r["cross"]}
    assert marked == {r["id"] for r in cross["rows"]} == {link}
    row = next(r for r in alle["rows"] if r["id"] == struct)
    assert row["cross_project"] is None and row["cross_side"] is None
