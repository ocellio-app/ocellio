"""lint_graph filters, paging and less noise (FR-4, task 06b088cb).

Owner 2026-11-28: "agents/MCP only". kinds / exclude_kinds, limit /
offset with real totals; stale skips skills, commits and closed tasks;
weak/orphans skip freshly migrated nodes; commits are duplicates by sha.
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from _az_helpers import bot_and_admin, save
from _mcp_helpers import call_ok


async def _age(pool, node_id: str, days: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET updated_at = now() - make_interval(days => $2) "
                           "WHERE id = $1::uuid", node_id, days)


def _titles(rows):
    return {r["title"] for r in rows}


@pytest.mark.asyncio
async def test_stale_skips_skills_commits_and_closed_tasks(pool):
    _, _, _, admin = await bot_and_admin(pool)
    old = {}
    for title, kind, props in (
            ("old note", "note", {}), ("old skill", "skill", {"name": "s"}),
            ("old commit", "commit", {"sha": "a" * 40}),
            ("old done task", "task", {"status": "done"}),
            ("old open task", "task", {"status": "open"})):
        old[title] = await save(pool, admin, kind=kind, title=title, properties=props)
        await _age(pool, old[title]["id"], 90)
    out = await call_ok(pool, admin, "lint_graph", {})
    assert _titles(out["stale"]) == {"old note", "old open task"}
    assert out["summary"]["stale"] == 2


@pytest.mark.asyncio
async def test_kind_filters_and_paging_with_real_totals(pool):
    _, _, _, admin = await bot_and_admin(pool)
    for i in range(5):
        await save(pool, admin, kind="note", title=f"lonely note {i}")
    await save(pool, admin, kind="concept", title="lonely concept")
    first = await call_ok(pool, admin, "lint_graph", {"kinds": ["note"], "limit": 2})
    second = await call_ok(pool, admin, "lint_graph",
                           {"kinds": ["note"], "limit": 2, "offset": 2})
    assert first["summary"]["orphans"] == 5 and len(first["orphans"]) == 2
    assert not _titles(first["orphans"]) & _titles(second["orphans"])
    without = await call_ok(pool, admin, "lint_graph", {"exclude_kinds": ["note"]})
    assert "lonely concept" in _titles(without["orphans"])
    assert not any(t.startswith("lonely note") for t in _titles(without["orphans"]))


@pytest.mark.asyncio
async def test_freshly_migrated_nodes_are_no_orphans_yet(pool):
    _, _, _, admin = await bot_and_admin(pool)
    today = date.today().isoformat()
    long_ago = (date.today() - timedelta(days=30)).isoformat()
    await save(pool, admin, kind="note", title="just migrated", properties={"migrated_at": today})
    await save(pool, admin, kind="note", title="migrated long ago",
               properties={"migrated_at": long_ago})
    await save(pool, admin, kind="note", title="broken stamp",
               properties={"migrated_at": "2026-13-99T??"})
    out = await call_ok(pool, admin, "lint_graph", {})
    assert "just migrated" not in _titles(out["orphans"])
    assert {"migrated long ago", "broken stamp"} <= _titles(out["orphans"])
    assert "just migrated" in _titles(
        (await call_ok(pool, admin, "lint_graph", {"grace_days": 0}))["orphans"])


@pytest.mark.asyncio
async def test_commits_are_duplicates_by_sha_not_by_title(pool):
    _, _, _, admin = await bot_and_admin(pool)
    for sha in ("1" * 40, "2" * 40):                  # same title, two commits
        await save(pool, admin, kind="commit", title="fix: same message",
                   properties={"sha": sha})
    for _ in range(2):                                # the same commit twice
        await save(pool, admin, kind="commit", title=f"feat: x {_}",
                   properties={"sha": "3" * 40})
    await save(pool, admin, kind="note", title="Same Note")
    await save(pool, admin, kind="note", title="same note")
    out = await call_ok(pool, admin, "lint_graph", {})
    groups = sorted(len(g["ids"]) for g in out["duplicate_titles"])
    titles = {g["title"] for g in out["duplicate_titles"]}
    assert groups == [2, 2] and "fix: same message" not in titles
