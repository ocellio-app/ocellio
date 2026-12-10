"""Tests for pulse_data: migration, condensation, feed, stats, visit marker."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from ocellio.web.pulse_data import (
    BAND_CHANNELS,
    GROUP_VERB,
    TYPE_GROUP,
    activity_band,
    condense,
    curator_status,
    feed_facets,
    filter_events,
    graph_stats,
    project_color_idx,
    pulse_feed,
    source_label,
    touch_pulse_seen,
)


@pytest.mark.asyncio
async def test_users_have_pulse_seen_columns(pool):
    async with pool.acquire() as conn:
        cols = {r["column_name"] for r in await conn.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name='users' AND column_name LIKE 'pulse_seen_%'")}
    assert cols == {"pulse_seen_prev", "pulse_seen_last"}


_T0 = datetime(2026, 7, 21, 10, 0, tzinfo=timezone.utc)


def _ev(minutes_ago, *, event_type="node_created", actor="laptop-agent",
        project_id="p1", project_title="Agent-Workbench",
        target_id="n1", title="ADR X", kind="decision"):
    return {"event_type": event_type, "target_id": target_id, "title": title,
            "kind": kind, "project_id": project_id, "project_title": project_title,
            "actor": actor, "created_at": _T0 - timedelta(minutes=minutes_ago)}


def test_condense_groups_same_actor_project_type_per_day():
    evs = [_ev(1, target_id="n1"), _ev(2, target_id="n2"), _ev(3, target_id="n3")]
    out = condense(evs)
    assert len(out) == 1
    g = out[0]
    assert (g["actor"], g["type_group"], g["count"]) == ("laptop-agent", "created", 3)
    assert g["day"] == _T0.date() and g["latest_at"] == evs[0]["created_at"]
    assert [i["target_id"] for i in g["items"]] == ["n1", "n2", "n3"]


def test_condense_splits_on_actor_project_type_and_day():
    evs = [
        _ev(1),
        _ev(2, actor="curator", event_type="edge_created"),
        _ev(3, project_id="p2", project_title="NIS2"),
        _ev(60 * 26),  # previous day → own group despite the same key
    ]
    out = condense(evs)
    assert len(out) == 4
    assert [g["latest_at"] for g in out] == sorted(
        (g["latest_at"] for g in out), reverse=True)


def test_condense_caps_items_at_8_but_counts_all():
    evs = [_ev(i, target_id=f"n{i}") for i in range(12)]
    g = condense(evs)[0]
    assert g["count"] == 12 and len(g["items"]) == 8


def test_condense_backward_compat_without_source():
    """Events without a ``source`` field must NOT break condense (backwards-
    compatible): source falls back to None, grouping stays unchanged."""
    evs = [_ev(1, target_id="n1"), _ev(2, target_id="n2"), _ev(3, target_id="n3")]
    out = condense(evs)
    assert len(out) == 1
    assert out[0]["count"] == 3
    assert out[0]["source"] is None and out[0]["source_label"] is None


def test_condense_carries_source_and_splits_on_it():
    """Source is part of the group key + carries a label; different
    sources with an otherwise equal key yield separate groups."""
    evs = [_ev(1, target_id="n1"),                              # source None
           dict(_ev(2, target_id="n2"), source="curator")]
    out = condense(evs)
    assert len(out) == 2
    cur = next(g for g in out if g["source"] == "curator")
    assert cur["source_label"] == "Curator"


def test_source_label_mapping():
    assert source_label("agent") == "MCP" and source_label("mcp") == "MCP"
    assert source_label("curator") == "Curator"
    assert source_label("github") == "GitHub"        # GitHub App: own badge
    assert source_label("import") == "Webhook"       # legacy route
    assert source_label("my-webhook") == "Webhook"
    assert source_label("weird") == "weird"
    assert source_label(None) is None and source_label("") is None


def test_type_groups_cover_known_event_types():
    assert TYPE_GROUP["node_created"] == "created"
    assert TYPE_GROUP["node_updated"] == "updated"
    assert TYPE_GROUP["edge_created"] == "linked"
    assert TYPE_GROUP["edge_invalidated"] == "linked"
    assert TYPE_GROUP["node_merged"] == "merged"
    assert TYPE_GROUP["node_archived"] == "archived"
    for group in set(TYPE_GROUP.values()):
        assert group in GROUP_VERB


@pytest.mark.asyncio
async def test_pulse_feed_resolves_titles_and_projects(pool, seed_node, seed_edge, seed_event):
    proj = await seed_node(kind="project", title="Agent-Workbench")
    doc = await seed_node(kind="document", title="Konzept v0.3")
    await seed_edge(doc, proj, label="part_of")
    await seed_event(doc, event_type="node_created", actor="laptop-agent")
    async with pool.acquire() as conn:
        groups = await pulse_feed(conn)
    g = next(g for g in groups if g["actor"] == "laptop-agent")
    assert g["type_group"] == "created" and g["count"] == 1
    assert g["project_title"] == "Agent-Workbench"
    assert g["items"][0]["title"] == "Konzept v0.3"


@pytest.mark.asyncio
async def test_pulse_feed_drops_secret_node_events(pool, seed_node, seed_event):
    sec = await seed_node(kind="secret", title="API-Key")
    await seed_event(sec, event_type="node_created", actor="agent-x")
    async with pool.acquire() as conn:
        groups = await pulse_feed(conn)
    assert all(g["actor"] != "agent-x" for g in groups)


@pytest.mark.asyncio
async def test_pulse_feed_edge_events_render_both_titles(pool, seed_node, seed_event):
    a = await seed_node(title="Links")
    b = await seed_node(title="Rechts")
    eid = str(__import__("uuid_extensions").uuid7())
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO events (id, event_type, target, target_id, payload,
                                   context, actor, source)
               VALUES ($1::uuid,'edge_created','edge',$1::uuid,
                       jsonb_build_object('src_id',$2::text,'dst_id',$3::text,
                                          'label','relates_to'),
                       'dev','curator','curator')""", eid, a, b)
        groups = await pulse_feed(conn)
    g = next(g for g in groups if g["type_group"] == "linked")
    assert g["items"][0]["title"] == "Links ↔ Rechts"


@pytest.mark.asyncio
async def test_pulse_feed_keeps_events_of_archived_nodes(pool, seed_node, seed_event):
    """Archiving/merging must NOT delete the event history from the feed,
    and node_archived must be able to render as type_group 'archived'."""
    n = await seed_node(title="Altlast")
    await seed_event(n, event_type="node_created", actor="laptop-agent")
    await seed_event(n, event_type="node_archived", actor="laptop-agent")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET status='archived' WHERE id=$1::uuid", n)
        groups = await pulse_feed(conn)
    mine = {g["type_group"] for g in groups if g["actor"] == "laptop-agent"}
    assert "created" in mine  # history survives the archiving
    assert "archived" in mine  # node_archived renders
    arch = next(g for g in groups if g["type_group"] == "archived")
    assert arch["items"][0]["title"] == "Altlast"


@pytest.mark.asyncio
async def test_pulse_feed_filters(pool, seed_node, seed_event):
    n = await seed_node(title="A")
    await seed_event(n, actor="alpha")
    await seed_event(n, actor="beta")
    async with pool.acquire() as conn:
        only_alpha = await pulse_feed(conn, actor="alpha")
        facets = await feed_facets(conn)
    assert {g["actor"] for g in only_alpha} == {"alpha"}
    assert "beta" in {a["value"] for a in facets["actors"]}


@pytest.mark.asyncio
async def test_pulse_feed_resolves_actor_uuid_to_user_name(
        pool, seed_user, seed_node, seed_event):
    """Real MCP events carry the user UUID in `actor` — feed and facets
    must resolve it to the display name; the filter contract (actor stays
    the raw UUID) must not change in the process."""
    user_id = await seed_user()
    n = await seed_node(title="Von Mensch")
    await seed_event(n, event_type="node_created", actor=str(user_id))
    async with pool.acquire() as conn:
        groups = await pulse_feed(conn)
        facets = await feed_facets(conn)
    g = next(g for g in groups if g["actor"] == str(user_id))
    assert g["actor_label"] == "Human"
    assert g["actor"] == str(user_id)
    facet = next(a for a in facets["actors"] if a["value"] == str(user_id))
    assert facet == {"value": str(user_id), "label": "Human"}


# ---- Puls v2.1: project selector facets ----------------------------------

@pytest.mark.asyncio
async def test_feed_facets_projects_counts_freshness_orphans_and_totals(
        pool, seed_node, seed_edge, seed_event):
    """Facets list ALL active project nodes (also without window activity:
    count 0 + freshness 'stale' + latest_rel None), sorted count desc then title;
    orphan_count counts events without a project, total_count all visible events."""
    now = datetime.now(timezone.utc)
    busy = await seed_node(kind="project", title="Busy")
    await seed_node(kind="project", title="Quiet")       # no window event
    await seed_node(kind="project", title="AaaZero")      # no window event
    d1 = await seed_node(kind="document", title="D1")
    d2 = await seed_node(kind="document", title="D2")
    await seed_edge(d1, busy, label="part_of")
    await seed_edge(d2, busy, label="part_of")
    await seed_event(d1, actor="a", created_at=now - timedelta(minutes=5))
    await seed_event(d2, actor="a", created_at=now - timedelta(hours=1))
    free = await seed_node(kind="concept", title="Frei")   # without a project
    await seed_event(free, actor="a")
    async with pool.acquire() as conn:
        facets = await feed_facets(conn)
    by = {p["title"]: p for p in facets["projects"]}
    assert by["Busy"]["count"] == 2 and by["Busy"]["freshness"] == "fresh"
    assert by["Busy"]["latest_rel"] is not None
    assert by["Quiet"]["count"] == 0 and by["Quiet"]["freshness"] == "stale"
    assert by["Quiet"]["latest_rel"] is None
    # Sorting: count desc, then title (AaaZero before Quiet on a tie at 0).
    assert [p["title"] for p in facets["projects"]] == ["Busy", "AaaZero", "Quiet"]
    assert facets["orphan_count"] == 1
    assert facets["total_count"] == 3


@pytest.mark.asyncio
async def test_pulse_feed_projekt_ohne_filters_to_orphan_events(
        pool, seed_node, seed_edge, seed_event):
    """Special value project_id='ohne' filters to events without a project assignment —
    project events disappear, orphan events stay."""
    proj = await seed_node(kind="project", title="P")
    din = await seed_node(kind="document", title="Drin")
    await seed_edge(din, proj, label="part_of")
    await seed_event(din, actor="a1")
    free = await seed_node(kind="concept", title="Frei")
    await seed_event(free, actor="a1")
    async with pool.acquire() as conn:
        groups = await pulse_feed(conn, project_id="ohne")
    titles = {i["title"] for g in groups for i in g["items"]}
    assert "Frei" in titles and "Drin" not in titles


@pytest.mark.asyncio
async def test_graph_stats_counts_visible_only(pool, seed_node):
    await seed_node(kind="concept", title="Sichtbar")
    await seed_node(kind="secret", title="Unsichtbar")
    async with pool.acquire() as conn:
        s = await graph_stats(conn)
    assert s["entity_count"] == 1 and s["user_count"] == 0


@pytest.mark.asyncio
async def test_curator_status_counts(pool, seed_node):
    n = await seed_node(title="X")
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO curator_queue (node_id, context) VALUES ($1::uuid,'dev')", n)
        s = await curator_status(conn)
    assert s == {"queue_pending": 1, "actions_7d": 0}


@pytest.mark.asyncio
async def test_touch_pulse_seen_new_visit_moves_marker(pool, seed_user):
    uid = await seed_user()
    async with pool.acquire() as conn:
        assert await touch_pulse_seen(conn, uid) is None          # first visit
        m1 = await touch_pulse_seen(conn, uid)                    # same visit
        assert m1 is None                                          # marker stable
        await conn.execute(
            "UPDATE users SET pulse_seen_last = now() - interval '2 hours' "
            "WHERE id = $1::uuid", uid)
        m2 = await touch_pulse_seen(conn, uid)                    # new visit
        assert m2 is not None                                      # marker = old last


# ---- Puls v2.2: activity band (idea 1) ------------------------------------

_NOW = datetime(2026, 7, 21, 12, 0, tzinfo=timezone.utc)


def _bev(dt, event_type="node_created"):
    """Minimal raw event for the band (reads only created_at + event_type)."""
    return {"event_type": event_type, "created_at": dt}


def test_activity_band_length_order_and_empty_days():
    band = activity_band([], now=_NOW, days=14)
    assert len(band) == 14                                   # length == days
    assert band[0]["date"] == _NOW.date() - timedelta(days=13)   # oldest day
    assert band[-1]["date"] == _NOW.date()                  # today last
    assert [d["date"] for d in band] == sorted(d["date"] for d in band)  # old→new
    # EMPTY days are included, with zero counters per channel.
    assert all(d["total"] == 0 for d in band)
    assert all(d["counts"] == {c: 0 for c in BAND_CHANNELS} for d in band)


def test_activity_band_counts_by_channel_and_bundles_other():
    evs = [
        _bev(_NOW, "node_created"), _bev(_NOW, "node_created"),
        _bev(_NOW, "edge_created"),           # → linked
        _bev(_NOW, "node_updated"),           # → updated
        _bev(_NOW, "node_merged"),            # → other
        _bev(_NOW, "node_archived"),          # → other
        _bev(_NOW, "reverted"),               # → other
    ]
    today = activity_band(evs, now=_NOW, days=14)[-1]
    assert today["counts"] == {"created": 2, "linked": 1, "updated": 1, "other": 3}
    assert today["total"] == 7


def test_activity_band_respects_window_and_day_bucketing():
    evs = [
        _bev(_NOW - timedelta(days=1)),    # yesterday
        _bev(_NOW - timedelta(days=13)),   # oldest day in the window
        _bev(_NOW - timedelta(days=20)),   # outside → ignored
    ]
    band = activity_band(evs, now=_NOW, days=14)
    by = {d["date"]: d for d in band}
    assert by[_NOW.date() - timedelta(days=1)]["counts"]["created"] == 1
    assert by[_NOW.date() - timedelta(days=13)]["counts"]["created"] == 1
    assert sum(d["total"] for d in band) == 2   # the 20-day-old event drops out


# ---- Puls v2.2: project color ladder (idea 2) --------------------------------

_UUID_A = "abcdef01-2345-6789-abcd-ef0123456789"   # → 0
_UUID_B = "deadbeef-dead-beef-dead-beefdeadbeef"   # → 1


def test_project_color_idx_deterministic_fixed_uuids():
    assert project_color_idx(_UUID_A) == 0
    assert project_color_idx(_UUID_B) == 1
    assert project_color_idx(_UUID_B) == 1   # stable across calls


def test_project_color_idx_distribution_and_fallback():
    uuids = [
        _UUID_A,                                    # 0
        _UUID_B,                                    # 1
        "11111111-1111-1111-1111-111111111111",     # 2
        "1f9fb0a0-0000-4000-8000-000000000000",     # 3
        "00000000-0000-0000-0000-000000000004",     # 4
    ]
    assert {project_color_idx(u) for u in uuids} == {0, 1, 2, 3, 4}
    assert all(0 <= project_color_idx(u) <= 4 for u in uuids)
    assert project_color_idx(None) == 0             # no project → neutral
    assert project_color_idx("kein-uuid") == 0      # invalid → neutral


def test_condense_carries_pj_idx_and_none_for_orphan():
    evs = [_ev(1, project_id=_UUID_B),
           _ev(2, project_id=None, project_title=None, target_id="n9")]
    out = condense(evs)
    withpj = next(g for g in out if g["project_id"])
    orphan = next(g for g in out if g["project_id"] is None)
    assert withpj["pj_idx"] == 1        # follows the project
    assert orphan["pj_idx"] is None     # orphan stays colorless


def test_filter_events_applies_filters_without_condensing():
    evs = [_ev(1, actor="a", event_type="node_created", target_id="n1"),
           _ev(2, actor="b", event_type="node_created", target_id="n2"),
           _ev(3, actor="a", event_type="edge_created", target_id="n3")]
    only_a = filter_events(evs, actor="a")
    assert len(only_a) == 2 and all(e["actor"] == "a" for e in only_a)   # uncondensed
    created = filter_events(evs, type_group="created")
    assert all(TYPE_GROUP.get(e["event_type"], "updated") == "created" for e in created)
    assert len(created) == 2
