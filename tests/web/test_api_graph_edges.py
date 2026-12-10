"""Pulse v3 B7 (a47, PR-6): /api/graph additively carries the edge fields
created_at, is_new, cross, valid_from, valid_to — global, in ego mode and with
as_of. The graph's time travel runs client-side: with ``?timeline=1`` (without
as_of) the edges ended in the last 14 days additionally come along, plus
``meta.timeline`` (14 day steps). Contract snapshot: v1 fields and counters
stay unchanged — also with timeline; ended edges to secrets,
archived nodes or nodes outside the context never appear."""
from __future__ import annotations

from datetime import timedelta

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web import timefmt


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin the German date/time formats (task 06b09311)."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)


OLD_EDGE = {"id", "source", "target", "relation"}
NEW_EDGE = {"created_at", "is_new", "cross", "valid_from", "valid_to"}


async def _scene(pool, seed_node, seed_edge, seed_user) -> dict[str, str]:
    """Alpha (A, C, secret S) and Beta (B); D archived, M in context musik.
    Edges with fixed times relative to now(); marker one day ago."""
    ids = {
        "PA": await seed_node(kind="project", title="Alpha"),
        "PB": await seed_node(kind="project", title="Beta"),
        "A": await seed_node(kind="concept", title="Anker"),
        "B": await seed_node(kind="concept", title="Brücke"),
        "C": await seed_node(kind="note", title="Chronik"),
        "S": await seed_node(kind="secret", title="Schlüssel", body="x"),
        "D": await seed_node(kind="note", title="Depot", status="archived"),
        "M": await seed_node(kind="note", title="Musik", context="musik"),
    }
    for src, dst in [("A", "PA"), ("C", "PA"), ("S", "PA"), ("B", "PB")]:
        ids[f"po_{src}"] = await seed_edge(ids[src], ids[dst], label="part_of")
    ids["e_ab"] = await seed_edge(ids["A"], ids["B"], label="mentions")      # cross, new
    ids["e_ac"] = await seed_edge(ids["A"], ids["C"], label="relates_to")    # old
    ids["e_cb_end"] = await seed_edge(ids["C"], ids["B"], label="mentions")  # vor 3 T beendet
    ids["e_ac_old"] = await seed_edge(ids["A"], ids["C"], label="depends_on")  # vor 20 T beendet
    ids["e_as_end"] = await seed_edge(ids["A"], ids["S"], label="mentions")  # Secret, beendet
    ids["e_as"] = await seed_edge(ids["A"], ids["S"], label="relates_to")    # Secret, aktiv
    ids["e_ad_end"] = await seed_edge(ids["A"], ids["D"], label="mentions")  # archiviert
    ids["e_am_end"] = await seed_edge(ids["A"], ids["M"], label="mentions")  # anderer Kontext
    d = timedelta(days=1)
    # (created_at vor, valid_to vor | None)
    times = {"e_ab": (timedelta(hours=1), None), "e_ac": (5 * d, None),
             "e_cb_end": (10 * d, 3 * d), "e_ac_old": (30 * d, 20 * d),
             "e_as_end": (6 * d, 2 * d), "e_as": (6 * d, None),
             "e_ad_end": (6 * d, 2 * d), "e_am_end": (6 * d, 2 * d)}
    async with pool.acquire() as conn:
        for key in (k for k in ids if k.startswith("po_")):
            await conn.execute("UPDATE edges SET created_at = now() - interval '40 days', "
                               "valid_from = now() - interval '40 days' WHERE id = $1::uuid",
                               ids[key])
        for key, (created, ended) in times.items():
            await conn.execute(
                "UPDATE edges SET created_at = now() - $2::interval, "
                "valid_from = now() - $2::interval, "
                "valid_to = CASE WHEN $3::interval IS NULL THEN NULL "
                "ELSE now() - $3::interval END WHERE id = $1::uuid",
                ids[key], created, ended)
    ids["uid"] = await seed_user()
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET pulse_seen_prev = now() - interval '1 day' "
                           "WHERE id = $1::uuid", ids["uid"])
    return ids


async def _get(client_factory, mint_session, ids, url: str) -> dict:
    async with client_factory({COOKIE_NAME: await mint_session(ids["uid"]), "ocellio_lang": "de"}) as c:
        r = await c.get(url)
    assert r.status_code == 200
    return r.json()


@pytest.mark.asyncio
async def test_edges_carry_the_new_fields_and_the_old_ones_unchanged(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    ids = await _scene(pool, seed_node, seed_edge, seed_user)
    data = await _get(client_factory, mint_session, ids, "/api/graph")
    by_id = {e["id"]: e for e in data["edges"]}
    # only active edges between visible nodes, v1 fields as before
    assert set(by_id) == {ids["po_A"], ids["po_C"], ids["po_B"], ids["e_ab"], ids["e_ac"]}
    assert {k: by_id[ids["e_ab"]][k] for k in OLD_EDGE} == {
        "id": ids["e_ab"], "source": ids["A"], "target": ids["B"], "relation": "mentions"}
    assert all(set(e) == OLD_EDGE | NEW_EDGE for e in data["edges"])
    ab, ac, po = by_id[ids["e_ab"]], by_id[ids["e_ac"]], by_id[ids["po_A"]]
    assert (ab["cross"], ab["is_new"]) == (True, True)
    assert (ac["cross"], ac["is_new"]) == (False, False)
    assert (po["cross"], po["is_new"]) == (False, False)            # part_of onto its own project
    assert all(e["valid_to"] is None for e in data["edges"])
    assert ab["created_at"].endswith("+00:00") and ab["valid_from"].endswith("+00:00")
    assert ab["created_at"] > ac["created_at"]
    # v1 counters: the secret edge counts as capped, ended edges not at all
    m = data["meta"]
    assert (m["total_edges"], m["dropped_edges"]) == (5, 2)
    assert m["timeline"] is None


@pytest.mark.asyncio
async def test_timeline_adds_edges_ended_in_the_last_fourteen_days_only(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    ids = await _scene(pool, seed_node, seed_edge, seed_user)
    now = await _get(client_factory, mint_session, ids, "/api/graph")
    data = await _get(client_factory, mint_session, ids, "/api/graph?timeline=1")
    by_id = {e["id"]: e for e in data["edges"]}
    # A→M lies in another context but is visible without ?context=
    assert set(by_id) == {e["id"] for e in now["edges"]} | {ids["e_cb_end"], ids["e_am_end"]}
    ended = by_id[ids["e_cb_end"]]
    assert set(ended) == OLD_EDGE | NEW_EDGE
    assert (ended["source"], ended["target"], ended["relation"]) == (ids["C"], ids["B"], "mentions")
    assert ended["valid_to"] is not None and ended["valid_to"] > ended["valid_from"]
    assert ended["cross"] is True
    # the current view stays the same: ended edges change no v1 counter
    for key in ("total_entities", "total_edges", "orphan_count", "dropped_edges"):
        assert data["meta"][key] == now["meta"][key], key
    assert [(n["id"], n["edge_count"], n["is_orphan"]) for n in data["nodes"]] == [
        (n["id"], n["edge_count"], n["is_orphan"]) for n in now["nodes"]]
    assert len(data["meta"]["timeline"]["stages"]) == 14


@pytest.mark.asyncio
async def test_ended_edges_never_leak_secrets_archived_or_other_contexts(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    ids = await _scene(pool, seed_node, seed_edge, seed_user)
    async with client_factory({COOKIE_NAME: await mint_session(ids["uid"]), "ocellio_lang": "de"}) as c:
        texts = [(await c.get(url)).text for url in (
            "/api/graph?timeline=1", "/api/graph?timeline=1&context=dev",
            f"/api/graph?timeline=1&focus={ids['A']}&depth=2")]
        scoped = (await c.get("/api/graph?timeline=1&context=dev")).json()
    for text in texts:
        for key in ("S", "e_as_end", "e_as", "D", "e_ad_end"):
            assert ids[key] not in text, key
        assert "Schlüssel" not in text
    assert ids["e_am_end"] not in {e["id"] for e in scoped["edges"]}
    assert ids["M"] not in {n["id"] for n in scoped["nodes"]}


@pytest.mark.asyncio
async def test_ego_mode_with_timeline_adds_the_neighbourhood_of_the_window(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    ids = await _scene(pool, seed_node, seed_edge, seed_user)
    plain = await _get(client_factory, mint_session, ids, f"/api/graph?focus={ids['A']}&depth=1")
    data = await _get(client_factory, mint_session, ids,
                      f"/api/graph?focus={ids['A']}&depth=1&timeline=1")
    # review a47: M was A's neighbour until two days ago (A→M ended) — the
    # stages show it like as_of does; secret S and archived D stay out
    assert {n["id"] for n in data["nodes"]} == {n["id"] for n in plain["nodes"]} | {ids["M"]}
    assert ids["e_cb_end"] not in {e["id"] for e in plain["edges"]}
    assert {ids["e_cb_end"], ids["e_am_end"]} <= {e["id"] for e in data["edges"]}
    assert ids["e_ac_old"] not in {e["id"] for e in data["edges"]}   # ended 20 days ago
    assert all(set(e) == OLD_EDGE | NEW_EDGE for e in data["edges"])
    assert data["meta"]["total_edges"] == plain["meta"]["total_edges"]
    assert data["meta"]["timeline"] is not None and plain["meta"]["timeline"] is None


@pytest.mark.asyncio
async def test_as_of_carries_the_fields_and_adds_no_ended_edges(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    ids = await _scene(pool, seed_node, seed_edge, seed_user)
    async with pool.acquire() as conn:
        as_of = (await conn.fetchval("SELECT now()") - timedelta(days=4)).isoformat()
    async with client_factory({COOKIE_NAME: await mint_session(ids["uid"]), "ocellio_lang": "de"}) as c:
        data = (await c.get("/api/graph", params={"as_of": as_of, "timeline": "1"})).json()
    by_id = {e["id"]: e for e in data["edges"]}
    # 4 days ago: C→B was still running (ended 3 d ago), A→B did not exist yet
    assert ids["e_cb_end"] in by_id and ids["e_ab"] not in by_id
    assert by_id[ids["e_cb_end"]]["valid_to"] is not None
    assert all(set(e) == OLD_EDGE | NEW_EDGE for e in data["edges"])
    # the fixed point in time is already the answer: no ended edges added,
    # the steps (slider labels) come along anyway
    assert set(by_id) == {ids["po_A"], ids["po_C"], ids["po_B"], ids["e_ac"], ids["e_cb_end"],
                          ids["e_am_end"]}
    assert len(data["meta"]["timeline"]["stages"]) == 14
    assert data["meta"]["as_of_label"]


@pytest.mark.asyncio
async def test_nodes_carry_their_creation_date_for_the_panel(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    """Graph v3 sidebar: "{n} connections · … · {new since you | date}" —
    the date comes from timefmt (DD.MM. or DD.MM.YYYY), never from the client."""
    ids = await _scene(pool, seed_node, seed_edge, seed_user)
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET created_at = '2025-03-04 10:00+00' "
                           "WHERE id = $1::uuid", ids["C"])
        now = await conn.fetchval("SELECT now()")
    data = await _get(client_factory, mint_session, ids, "/api/graph")
    by_id = {n["id"]: n for n in data["nodes"]}
    assert by_id[ids["C"]]["created_label"] == "04.03.2025"
    assert by_id[ids["A"]]["created_label"] == timefmt.fmt_date(now, now=now)
    ego = await _get(client_factory, mint_session, ids, f"/api/graph?focus={ids['A']}&depth=1")
    assert all("created_label" in n for n in ego["nodes"])
