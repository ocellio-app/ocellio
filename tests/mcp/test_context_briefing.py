"""context_load(mode="briefing") and property_keys (FR-2, task 06b088ca).

owner 2026-11-28: "a mode on context_load". A session start gets focus
projects, open tasks waiting for someone (needs_<who> = true), the latest
handoff per focus project and proposed decisions — scoped like every read —
and property_keys trims the properties of context_load, list and search.
"""
from __future__ import annotations

import pytest

from _az_helpers import bot_and_admin, save
from _mcp_helpers import call_ok, call_tool

FAT = {f"field_{i}": i for i in range(30)}


async def _seed(pool, admin):
    focus = await save(pool, admin, kind="project", title="Focus P",
                       properties={"focus_class": "focus", "status": "active", **FAT})
    await save(pool, admin, kind="project", title="Parked P",
               properties={"focus_class": "parked"})
    await save(pool, admin, kind="project", title="Private focus", context="privat",
               properties={"focus_class": "focus"})
    await save(pool, admin, kind="task", title="Ask owner",
               properties={"needs_owner": True, "status": "open", "priority": "P1"})
    await save(pool, admin, kind="task", title="Needs root",
               properties={"needs_root": True, "status": "open"})
    await save(pool, admin, kind="task", title="Done already",
               properties={"needs_owner": True, "status": "done"})
    await save(pool, admin, kind="task", title="Not waiting",
               properties={"needs_owner": False, "status": "open"})
    for day in ("2026-11-26", "2026-11-27"):
        await save(pool, admin, kind="fact", title=f"Handoff {day}", part_of=focus["id"],
                   properties={"session_type": "handoff", "session_date": day,
                               "session_id": "s", "agent_id": "a", "outcome": day})
    await save(pool, admin, kind="decision", title="ADR proposed",
               properties={"status": "proposed"}, related=[
                   {"to_id": focus["id"], "relation": "part_of"}])
    await save(pool, admin, kind="decision", title="ADR accepted",
               properties={"status": "accepted"}, related=[
                   {"to_id": focus["id"], "relation": "part_of"}])
    return focus


def _titles(section):
    return [i["title"] for i in section["items"]]


@pytest.mark.asyncio
async def test_briefing_sections(pool):
    _, _, _, admin = await bot_and_admin(pool)
    focus = await _seed(pool, admin)
    out = await call_ok(pool, admin, "context_load", {"mode": "briefing"})
    b = out["briefing"]
    assert out["mode"] == "briefing" and "nodes" not in out
    assert set(_titles(b["focus_projects"])) == {"Focus P", "Private focus"}
    assert set(_titles(b["waiting"])) == {"Ask owner", "Needs root"}
    needs = {i["title"]: i["needs"] for i in b["waiting"]["items"]}
    assert needs == {"Ask owner": ["needs_owner"], "Needs root": ["needs_root"]}
    assert [(i["title"], i["project_id"]) for i in b["latest_handoffs"]["items"]] == [
        ("Handoff 2026-11-27", focus["id"])]
    assert _titles(b["proposed_decisions"]) == ["ADR proposed"]
    # Default property selection keeps a briefing short.
    project = next(i for i in b["focus_projects"]["items"] if i["title"] == "Focus P")
    assert project["properties"] == {"focus_class": "focus", "status": "active"}


@pytest.mark.asyncio
async def test_briefing_is_scoped(pool):
    _, bot, _, admin = await bot_and_admin(pool)       # bot sees only 'dev'
    await _seed(pool, admin)
    b = (await call_ok(pool, bot, "context_load", {"mode": "briefing"}))["briefing"]
    assert _titles(b["focus_projects"]) == ["Focus P"]
    assert b["focus_projects"]["total"] == 1


@pytest.mark.asyncio
async def test_property_keys_in_every_mode_and_tool(pool):
    _, _, _, admin = await bot_and_admin(pool)
    await _seed(pool, admin)
    b = (await call_ok(pool, admin, "context_load",
                       {"mode": "briefing", "property_keys": []}))["briefing"]
    assert all(i["properties"] == {} for i in b["focus_projects"]["items"])
    recent = await call_ok(pool, admin, "context_load",
                           {"kinds": ["project"], "property_keys": ["focus_class"]})
    assert {n["title"]: n["properties"] for n in recent["nodes"]}["Focus P"] == {
        "focus_class": "focus"}
    listed = await call_ok(pool, admin, "list_entities",
                           {"kind": "project", "property_keys": ["status"]})
    assert {e["title"]: e["properties"] for e in listed["entities"]}["Focus P"] == {
        "status": "active"}
    found = await call_ok(pool, admin, "search_entities",
                          {"query": "Focus P", "rerank": False, "property_keys": []})
    assert found["hits"] and all(h["node"]["properties"] == {} for h in found["hits"])
    # Without property_keys nothing changes.
    full = await call_ok(pool, admin, "list_entities", {"kind": "project"})
    assert len({e["title"]: e for e in full["entities"]}["Focus P"]["properties"]) == 32


@pytest.mark.asyncio
async def test_unknown_mode_is_a_clean_error(pool):
    _, _, _, admin = await bot_and_admin(pool)
    got = await call_tool(pool, admin, "context_load", {"mode": "everything"})
    assert got["error"]["domain_code"] == "invalid_argument"
