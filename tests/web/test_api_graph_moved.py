"""Graph v3 (spec §5.6, a47): the sidebar "Was sich bewegt hat" reads
/api/graph/moved — the feed groups of the pulse (one event resolution, condense)
since the visit marker, per group actor, verb, project, time and the node
that a click selects. The marker is only read (only /pulse advances it);
secrets never appear (guardrail of resolve_events)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web.graph_moved import MOVED_CAP, moved_rows
from ocellio.web.pulse_data import project_color_idx


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin the German date/time formats (task 06b09311)."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)


KEYS = {"type_group", "actor_label", "verb", "title", "more_n", "project_id",
        "project_title", "pj_idx", "rel", "at", "node_id", "node_ids"}


async def _scene(pool, seed_node, seed_edge, seed_event, seed_user) -> dict[str, str]:
    ids = {
        "P": await seed_node(kind="project", title="Alpha"),
        "N1": await seed_node(kind="task", title="Neu angelegt"),
        "N2": await seed_node(kind="note", title="Schon älter"),
        "O": await seed_node(kind="note", title="Ohne Projekt"),
        "S": await seed_node(kind="secret", title="Schlüssel", body="x"),
    }
    await seed_edge(ids["N1"], ids["P"], label="part_of")
    await seed_edge(ids["N2"], ids["P"], label="part_of")
    await seed_edge(ids["S"], ids["P"], label="part_of")
    ids["E"] = await seed_edge(ids["N1"], ids["N2"], label="mentions")
    ids["uid"] = await seed_user()
    async with pool.acquire() as conn:
        now = await conn.fetchval("SELECT now()")
        await conn.execute("UPDATE users SET pulse_seen_prev = $2 WHERE id = $1::uuid",
                           ids["uid"], now - timedelta(days=1))
    h = timedelta(hours=1)
    await seed_event(ids["N1"], actor=ids["uid"], created_at=now - 2 * h)
    await seed_event(ids["N2"], actor=ids["uid"], created_at=now - timedelta(days=3))
    await seed_event(ids["O"], actor="curator", created_at=now - h / 2)
    await seed_event(ids["S"], actor=ids["uid"], created_at=now - h)
    await seed_event(ids["E"], event_type="edge_created", target="edge",
                     actor=ids["uid"], created_at=now - h)
    ids["marker"] = (now - timedelta(days=1)).isoformat()
    return ids


@pytest.mark.asyncio
async def test_moved_lists_the_new_groups_since_the_marker(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_event, seed_user):
    ids = await _scene(pool, seed_node, seed_edge, seed_event, seed_user)
    async with client_factory({COOKIE_NAME: await mint_session(ids["uid"]), "ocellio_lang": "de"}) as c:
        r = await c.get("/api/graph/moved")
    assert r.status_code == 200
    data = r.json()
    assert data["since"] is not None and data["label"].startswith("Seit deinem letzten Besuch ")
    groups = data["groups"]
    assert all(set(g) == KEYS for g in groups)
    assert [g["title"] for g in groups] == ["Ohne Projekt", "Neu angelegt ↔ Schon älter",
                                            "Neu angelegt"]
    orphan, link, created = groups
    assert (orphan["actor_label"], orphan["verb"], orphan["project_id"]) == (
        "Kurator", "legte 1 Entität an", None)
    assert orphan["pj_idx"] is None and orphan["node_id"] == ids["O"]
    assert (link["type_group"], link["verb"], link["node_id"]) == (
        "linked", "änderte 1 Verknüpfung", ids["N1"])
    assert created["actor_label"] == "Human"
    assert (created["project_id"], created["project_title"], created["pj_idx"]) == (
        ids["P"], "Alpha", project_color_idx(ids["P"]))
    assert created["node_ids"] == [ids["N1"]] and created["rel"]
    assert data["hidden_n"] == 0
    # Secret: neither title nor ID; the marker stays where it was (read only)
    assert "Schlüssel" not in r.text and ids["S"] not in r.text
    async with pool.acquire() as conn:
        marker = await conn.fetchval("SELECT pulse_seen_prev FROM users WHERE id = $1::uuid",
                                     ids["uid"])
    assert marker.isoformat() == ids["marker"]


@pytest.mark.asyncio
async def test_without_a_marker_the_last_fourteen_days_count(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_event, seed_user):
    ids = await _scene(pool, seed_node, seed_edge, seed_event, seed_user)
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET pulse_seen_prev = NULL WHERE id = $1::uuid",
                           ids["uid"])
    async with client_factory({COOKIE_NAME: await mint_session(ids["uid"]), "ocellio_lang": "de"}) as c:
        data = (await c.get("/api/graph/moved")).json()
    assert (data["since"], data["label"]) == (None, "Letzte 14 Tage")
    assert "Schon älter" in [g["title"] for g in data["groups"]]


@pytest.mark.asyncio
async def test_moved_needs_a_session(client_factory):
    async with client_factory({"ocellio_lang": "de"}) as c:
        r = await c.get("/api/graph/moved")
    assert r.status_code == 302


def _group(i: int, **kw) -> dict:
    at = datetime(2026, 9, 29, 12, 30, tzinfo=timezone.utc) - timedelta(minutes=i)
    g = {"type_group": "created", "actor_label": "Kim", "count": 1, "project_id": None,
         "project_title": None, "pj_idx": None, "latest_at": at,
         "day": at.date(), "items": [{"target_id": f"n{i}", "title": f"T{i}",
                                      "kind": "note", "event_type": "node_created"}]}
    g.update(kw)
    return g


def test_pushes_select_their_project_and_the_list_is_capped():
    now = datetime(2026, 9, 29, 14, 30, tzinfo=timezone.utc)
    push = _group(0, type_group="pushed", count=3, project_id="p1", project_title="Alpha",
                  pj_idx=2, items=[{"target_id": "row-1", "title": "fix: x", "kind": "commit",
                                    "event_type": "push_received"}] * 3)
    rows, hidden = moved_rows([push] + [_group(i) for i in range(1, MOVED_CAP + 5)],
                              since=None, now=now)
    assert len(rows) == MOVED_CAP and hidden == 5
    assert (rows[0]["node_id"], rows[0]["node_ids"]) == ("p1", ["p1"])
    assert rows[0]["verb"] == "pushte 3 Commits" and rows[0]["more_n"] == 2
    assert rows[1]["rel"] == "vor 2 Std"         # today (Berlin): relative
    # yesterday: day and time per timefmt instead of "vor 1 Tg"
    old = moved_rows([_group(0, latest_at=now - timedelta(days=1))], since=None, now=now)[0]
    assert old[0]["rel"] == "gestern 16:30"
