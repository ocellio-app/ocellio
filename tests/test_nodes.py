import pytest
from ocellio.core.nodes import create_node, update_node, archive_node
from ocellio.domain.events import CreateNode, UpdateNode
from ocellio.domain.errors import VersionConflict, NotFound


async def test_create_node_projects_row(pool):
    n = await create_node(pool, CreateNode(title="Alpha", kind="concept",
                                           context="dev"), actor="agent:t")
    assert n["title"] == "Alpha"
    assert n["version"] == 1
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM nodes WHERE id = $1", n["id"])
        ev = await conn.fetchrow(
            "SELECT * FROM events WHERE target_id = $1", n["id"])
    assert row["status"] == "active"
    assert ev["event_type"] == "node_created"
    assert row["last_event_seq"] == ev["seq"]


async def test_update_node_bumps_version_and_stores_preimage(pool):
    n = await create_node(pool, CreateNode(title="A", context="dev"),
                          actor="agent:t")
    updated = await update_node(
        pool, UpdateNode(id=n["id"], expected_version=1, title="B"),
        actor="agent:t")
    assert updated["title"] == "B"
    assert updated["version"] == 2
    async with pool.acquire() as conn:
        ev = await conn.fetchrow(
            "SELECT payload FROM events WHERE target_id = $1 "
            "AND event_type = 'node_updated'", n["id"])
    import json
    assert json.loads(ev["payload"])["pre_image"]["title"] == "A"


async def test_update_node_version_conflict(pool):
    n = await create_node(pool, CreateNode(title="A", context="dev"),
                          actor="agent:t")
    with pytest.raises(VersionConflict):
        await update_node(
            pool, UpdateNode(id=n["id"], expected_version=99, title="B"),
            actor="agent:t")


async def test_archive_node(pool):
    n = await create_node(pool, CreateNode(title="A", context="dev"),
                          actor="agent:t")
    archived = await archive_node(pool, n["id"], expected_version=1,
                                  actor="agent:t")
    assert archived["status"] == "archived"
    assert archived["version"] == 2


async def test_update_missing_node_raises(pool):
    from ocellio.domain.ids import new_id
    with pytest.raises(NotFound):
        await update_node(
            pool, UpdateNode(id=new_id(), expected_version=1, title="x"),
            actor="agent:t")


@pytest.mark.asyncio
async def test_source_defaults_to_agent(pool):
    n = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    async with pool.acquire() as conn:
        src = await conn.fetchval(
            "SELECT source FROM events WHERE target_id=$1::uuid AND event_type='node_created'",
            n["id"])
    assert src == "agent"


@pytest.mark.asyncio
async def test_source_import_lands_in_event(pool):
    n = await create_node(pool, CreateNode(title="B", context="dev"),
                          actor="webhook:github", source="import")
    async with pool.acquire() as conn:
        src = await conn.fetchval(
            "SELECT source FROM events WHERE target_id=$1::uuid AND event_type='node_created'",
            n["id"])
    assert src == "import"


async def test_create_node_with_github_source_persists_source(pool):
    """End-to-end: core.create_node passes source="github" through to the event row
    (the app webhook creates commit nodes this way, Spec §6.3 step 6)."""
    n = await create_node(pool, CreateNode(title="feat: refs", kind="commit", context="dev"),
                          actor="github", source="github")
    async with pool.acquire() as conn:
        src = await conn.fetchval("SELECT source FROM events WHERE target_id = $1", n["id"])
    assert src == "github"
