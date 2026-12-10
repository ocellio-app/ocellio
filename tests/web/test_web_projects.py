"""Shared project list of the admin forms (`ocellio.web._projects`).

/webhooks (source creation) and /integrations/github (repo↔project assignment)
read two verbatim copies of the same query until review round 1. Here lies
the one truth: normalization, sorting, filter — plus a structure test
that does not let the copy come back."""
from __future__ import annotations

import json
from pathlib import Path

from uuid_extensions import uuid7

from ocellio.web._projects import active_projects

_PROJECT_SQL = "FROM nodes WHERE status='active' AND kind='project' ORDER BY title"


async def _node(pool, *, title: str, kind: str = "project", status: str = "active",
                repo: str | None = None) -> str:
    nid = str(uuid7())
    props = json.dumps({"github_repo": repo} if repo else {})
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO nodes (id, kind, title, body, properties, context, status,"
            " last_event_seq) VALUES ($1::uuid,$2,$3,'',$4::jsonb,'dev',$5,0)",
            nid, kind, title, props, status)
    return nid


async def test_active_projects_sorted_by_title_with_normalized_repo(pool):
    await _node(pool, title="Zeta", repo="https://github.com/acme-org/ocellio.git")
    await _node(pool, title="Alpha", repo="acme-org/andere")
    async with pool.acquire() as conn:
        rows = await active_projects(conn)
    assert [r["title"] for r in rows] == ["Alpha", "Zeta"]
    assert rows[1]["github_repo"] == "acme-org/ocellio"   # URL → owner/name
    assert rows[0]["context"] == "dev"
    assert all(isinstance(r["id"], str) for r in rows)


async def test_active_projects_skips_archived_nodes_and_other_kinds(pool):
    await _node(pool, title="Archiviert", status="archived")
    await _node(pool, title="Kein Projekt", kind="concept")
    keep = await _node(pool, title="Aktiv")
    async with pool.acquire() as conn:
        rows = await active_projects(conn)
    assert [r["id"] for r in rows] == [keep]


async def test_active_projects_repo_is_none_when_unset_or_unparseable(pool):
    await _node(pool, title="Ohne Repo")
    await _node(pool, title="Kaputt", repo="kein-owner-name")
    async with pool.acquire() as conn:
        rows = await active_projects(conn)
    assert [r["github_repo"] for r in rows] == [None, None]


def test_project_query_lives_exactly_once_in_the_web_package():
    """Regression (review task 9): the same query stood in integrations.py AND
    webhooks.py. It may only live in the shared helper."""
    hits = sorted(p.name for p in Path("src/ocellio/web").rglob("*.py")
                  if _PROJECT_SQL in p.read_text())
    assert hits == ["_projects.py"]
