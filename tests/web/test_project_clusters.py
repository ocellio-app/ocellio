"""Unit tests for the project dashboard aggregation (ledger_data.project_clusters).

One row per active kind='project' node + an 'Ohne Projekt' catch-all; members
are the active src nodes of a project's inbound part_of edges. Secrets must never
appear in any count/kind/member/edge; a project's last_change reflects its
members' activity (not the container's own create time)."""
import pytest

from ocellio.web.ledger_data import project_clusters


def _by_name(rows, name):
    return next((r for r in rows if r["name"] == name), None)


@pytest.mark.asyncio
async def test_row_per_project_with_members_excludes_secrets(
        pool, seed_node, seed_edge):
    p = await seed_node(kind="project", title="Alpha", context="dev")
    a = await seed_node(kind="concept", title="C1", context="dev")
    b = await seed_node(kind="task", title="T1", context="dev")
    s = await seed_node(kind="secret", title="SECRETKEY", context="dev")
    for child in (a, b, s):
        await seed_edge(child, p, label="part_of")
    async with pool.acquire() as conn:
        rows = await project_clusters(conn)
    alpha = _by_name(rows, "Alpha")
    assert alpha is not None
    assert alpha["entity_count"] == 2                       # secret excluded
    assert alpha["id"] == p and alpha["context"] == "dev"
    assert alpha["href"] == f"/entities/{p}"
    kinds = {k["kind"] for k in alpha["kinds"]}
    assert kinds == {"concept", "task"} and "secret" not in kinds
    assert alpha["kind_count"] == 2
    assert all(m["title"] != "SECRETKEY" for m in alpha["members"])


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_orphan_row_for_unparented_nodes(pool, seed_node, seed_edge):
    p = await seed_node(kind="project", title="Alpha", context="dev")
    inside = await seed_node(kind="concept", title="Inside", context="dev")
    await seed_edge(inside, p, label="part_of")
    await seed_node(kind="note", title="Loose", context="dev")   # no project
    async with pool.acquire() as conn:
        rows = await project_clusters(conn)
    orphan = _by_name(rows, "Ohne Projekt")
    assert orphan is not None
    assert orphan["id"] is None and orphan["href"] == "/entities"
    assert orphan["entity_count"] == 1
    assert any(m["title"] == "Loose" for m in orphan["members"])
    # the project node itself is its own row, never an orphan member
    assert all(m["title"] != "Alpha" for m in orphan["members"])


@pytest.mark.asyncio
async def test_subproject_counts_as_member_of_parent(pool, seed_node, seed_edge):
    parent = await seed_node(kind="project", title="Parent", context="dev")
    child = await seed_node(kind="project", title="Child", context="dev")
    await seed_edge(child, parent, label="part_of")
    leaf = await seed_node(kind="fact", title="Leaf", context="dev")
    await seed_edge(leaf, child, label="part_of")
    async with pool.acquire() as conn:
        rows = await project_clusters(conn)
    par = _by_name(rows, "Parent")
    ch = _by_name(rows, "Child")
    assert par["entity_count"] == 1                         # the sub-project
    assert {k["kind"] for k in par["kinds"]} == {"project"}
    assert any(m["title"] == "Child" for m in par["members"])
    assert ch["entity_count"] == 1                          # its own leaf member
    assert any(m["title"] == "Leaf" for m in ch["members"])


@pytest.mark.asyncio
async def test_members_capped_at_8(pool, seed_node, seed_edge):
    p = await seed_node(kind="project", title="Big", context="dev")
    for i in range(12):
        m = await seed_node(kind="concept", title=f"M{i}", context="dev")
        await seed_edge(m, p, label="part_of")
    async with pool.acquire() as conn:
        rows = await project_clusters(conn)
    big = _by_name(rows, "Big")
    assert big["entity_count"] == 12
    assert len(big["members"]) <= 8


@pytest.mark.asyncio
async def test_edge_count_same_project_only(pool, seed_node, seed_edge):
    p = await seed_node(kind="project", title="P", context="dev")
    q = await seed_node(kind="project", title="Q", context="dev")
    a = await seed_node(title="A", context="dev")
    b = await seed_node(title="B", context="dev")
    c = await seed_node(title="C", context="dev")
    await seed_edge(a, p, label="part_of")
    await seed_edge(b, p, label="part_of")
    await seed_edge(c, q, label="part_of")
    await seed_edge(a, b)            # both in P → counts for P
    await seed_edge(a, c)            # P↔Q member → counts for neither
    async with pool.acquire() as conn:
        rows = await project_clusters(conn)
    assert _by_name(rows, "P")["edge_count"] == 1
    assert _by_name(rows, "Q")["edge_count"] == 0


@pytest.mark.asyncio
async def test_edge_count_excludes_secret_endpoint(pool, seed_node, seed_edge):
    p = await seed_node(kind="project", title="P", context="dev")
    a = await seed_node(kind="concept", title="A", context="dev")
    sec = await seed_node(kind="secret", title="S", context="dev")
    await seed_edge(a, p, label="part_of")
    await seed_edge(sec, p, label="part_of")
    await seed_edge(a, sec)         # visible↔secret → must NOT count
    async with pool.acquire() as conn:
        rows = await project_clusters(conn)
    assert _by_name(rows, "P")["edge_count"] == 0


@pytest.mark.asyncio
async def test_last_change_and_sparkline_from_member_events(
        pool, seed_node, seed_edge, seed_event):
    p = await seed_node(kind="project", title="P", context="dev")
    m = await seed_node(kind="concept", title="M", context="dev")
    await seed_edge(m, p, label="part_of")
    await seed_event(m, event_type="node_updated", context="dev")
    async with pool.acquire() as conn:
        rows = await project_clusters(conn)
    row = _by_name(rows, "P")
    assert row["last_change"] is not None
    assert len(row["sparkline"]) == 14
    assert all(isinstance(x, int) for x in row["sparkline"])
    assert sum(row["sparkline"]) >= 1


@pytest.mark.asyncio
async def test_empty_project_reads_stale_and_sorts_last(
        pool, seed_node, seed_edge, seed_event):
    empty = await seed_node(kind="project", title="Empty", context="dev")
    active = await seed_node(kind="project", title="Active", context="dev")
    m = await seed_node(kind="concept", title="M", context="dev")
    await seed_edge(m, active, label="part_of")
    await seed_event(m, context="dev")
    async with pool.acquire() as conn:
        rows = await project_clusters(conn)
    assert _by_name(rows, "Empty")["last_change"] is None    # no member activity
    names = [r["name"] for r in rows]
    assert names.index("Active") < names.index("Empty")      # active sorts first


@pytest.mark.asyncio
async def test_empty_graph_returns_empty(pool):
    async with pool.acquire() as conn:
        rows = await project_clusters(conn)
    assert rows == []
