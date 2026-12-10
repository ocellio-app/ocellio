"""Projects v3 (a43, spec 2026-09-29 §5.3/§5.4): project list and project
detail as rendered pages. Render assertions as string checks on r.text
(convention from test_pages.py).

List: order like the pulse tiles (events in the window), "+n new",
sparkline, "⇄ n projects", "No project" last, quiet projects with a date
instead of ISO. Detail: stat cards (decisions admin only), explorer filters as
links, empty state with reset, steps of 50, compact history without daily
summaries, ego with new/cross marking, the marker stays put, no
style= (CSP), secrets nowhere.
"""
from __future__ import annotations

import re
from datetime import timedelta

import pytest

from ocellio.auth.sessions import COOKIE_NAME


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin German wording (task 06b09311); English is covered by the catalog."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)



async def _get(client_factory, seed_user, mint_session, path, *, is_admin=False):
    tok = await mint_session(await seed_user(is_admin=is_admin))
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        return await c.get(path)


async def _now(pool):
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT now()")


async def _member(seed_node, seed_edge, proj, title, kind="document"):
    nid = await seed_node(kind=kind, title=title)
    await seed_edge(nid, proj, label="part_of")
    return nid


# ---- List ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_list_orders_like_the_pulse_tiles(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    ruhig = await seed_node(kind="project", title="Aaa ruhig")
    wenig = await seed_node(kind="project", title="Wenig")
    viel = await seed_node(kind="project", title="Viel")
    await _member(seed_node, seed_edge, ruhig, "R1")
    w1 = await _member(seed_node, seed_edge, wenig, "W1")
    v1 = await _member(seed_node, seed_edge, viel, "V1")
    await seed_event(w1, event_type="node_created", actor="a1")
    for _ in range(3):
        await seed_event(v1, event_type="node_updated", actor="a1")
    await seed_node(kind="note", title="Lose")                 # "No project"
    r = await _get(client_factory, seed_user, mint_session, "/projects")
    order = [m for m in re.findall(r'<b class="pl-title"[^>]*>([^<]+)</b>', r.text)]
    assert order == ["Viel", "Wenig", "Aaa ruhig", "Ohne Projekt"]


@pytest.mark.asyncio
async def test_list_row_anatomy(pool, client_factory, seed_user, mint_session,
                                seed_node, seed_edge, seed_event):
    a = await seed_node(kind="project", title="Alpha")
    b = await seed_node(kind="project", title="Beta")
    a1 = await _member(seed_node, seed_edge, a, "A-Doku")
    b1 = await _member(seed_node, seed_edge, b, "B-Doku")
    await seed_edge(a1, b1, label="mentions")
    await seed_event(a1, event_type="node_created", actor="a1")
    r = await _get(client_factory, seed_user, mint_session, "/projects")
    row = r.text.split(f'href="/projects/{a}"', 1)[1].split("</a>", 1)[0]
    assert '<span class="px-new"' in row and "+1 neu" in row     # without a marker: window
    assert "⇄ 1 Projekt</span>" in row
    assert row.count('class="spark-bar') == 14
    assert ('"pl-last-t">a1 legte 1 Entität an — A-Doku</span>'
            '<span class="pl-last-rel">· gerade eben<') in row      # the time never truncates
    assert '<span class="px-tag">kein Repo</span>' in row and "Öffnen →" in row
    assert "keine Tasks" in row
    assert " style=" not in r.text


@pytest.mark.asyncio
async def test_quiet_project_shows_a_german_date(pool, client_factory, seed_user,
                                                 mint_session, seed_node, seed_edge):
    p = await seed_node(kind="project", title="Still")
    doc = await _member(seed_node, seed_edge, p, "Alt")
    now = await _now(pool)
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET updated_at = $1 WHERE id = $2::uuid",
                           now - timedelta(days=60), doc)
    r = await _get(client_factory, seed_user, mint_session, "/projects")
    row = r.text.split(f'href="/projects/{p}"', 1)[1].split("</a>", 1)[0]
    assert re.search(r"zuletzt \d\d\.\d\d\.(\d{4})?<", row)
    assert not re.search(r"\d{4}-\d\d-\d\d", row)


# ---- Detail -----------------------------------------------------------------

async def _detail_scene(seed_node, seed_edge, seed_event):
    ids = {"P": await seed_node(kind="project", title="Alpha"),
           "Q": await seed_node(kind="project", title="Beta")}
    ids["p1"] = await _member(seed_node, seed_edge, ids["P"], "Anker", kind="task")
    ids["p2"] = await _member(seed_node, seed_edge, ids["P"], "Zweiter", kind="task")
    ids["q1"] = await _member(seed_node, seed_edge, ids["Q"], "Gegenüber")
    ids["cross"] = await seed_edge(ids["p1"], ids["q1"], label="mentions")
    ids["inner"] = await seed_edge(ids["p1"], ids["p2"], label="blocks")
    await seed_event(ids["p1"], event_type="node_created", actor="a1")
    return ids


@pytest.mark.asyncio
async def test_detail_stat_cards_admin_and_member(
        pool, client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    ids = await _detail_scene(seed_node, seed_edge, seed_event)
    for edge in (ids["cross"], ids["inner"]):       # stat 1 counts the feed rows
        await seed_event(edge, target="edge", event_type="edge_created", actor="a1")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET properties = '{\"status\":\"blocked\"}'::jsonb "
                           "WHERE id = $1::uuid", ids["p2"])
        await conn.execute(
            "INSERT INTO proposals (id, action_type, payload, confidence, proposed_by,"
            " target_refs, context) VALUES (gen_random_uuid(), 'merge', '{}'::jsonb, 0.9,"
            " 'curator', ARRAY[$1::uuid, $2::uuid], 'dev')", ids["p1"], ids["p2"])
    admin = await _get(client_factory, seed_user, mint_session, f"/projects/{ids['P']}",
                       is_admin=True)
    stats = admin.text.split('class="pd-stats"', 1)[1].split("</section>", 1)[0]
    labels = re.findall(r'<span class="pd-stat-label">([^<]+)</span>', stats)
    assert labels == ["Neu seit dir", "Verbindungen zu anderen Projekten", "Blockiert",
                      "Entscheidungen"]
    nums = re.findall(r'<span class="pd-stat-n">([^<]+)</span>', stats)
    assert nums == ["2", "1", "1", "1"]                            # created + linked
    assert ('<span class="pd-part">aus 2 neuen Kanten</span> · '
            '<span class="pd-part">1 Entität</span>') in stats   # never between number and word
    assert 'title="Beta">Beta</span>' in stats                    # neighboring project
    assert "wartet auf Abhängigkeit" in stats
    member = await _get(client_factory, seed_user, mint_session, f"/projects/{ids['P']}")
    stats = member.text.split('class="pd-stats"', 1)[1].split("</section>", 1)[0]
    assert "Entscheidungen" not in stats and stats.count('class="pd-stat ') == 3


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_explorer_filters_are_links_and_rows_expand(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    ids = await _detail_scene(seed_node, seed_edge, seed_event)
    base = f"/projects/{ids['P']}"
    r = await _get(client_factory, seed_user, mint_session, base)
    kx = r.text.split('id="kanten"', 1)[1].split("</section>", 1)[0]
    for mode, label in (("cross", "Zwischen Projekten"), ("neu", "Neu seit dir"),
                        ("curator", "Vom Kurator")):
        assert f'href="{base}?kanten={mode}#kanten">{label}</a>' in kx
    assert f'href="{base}#kanten" aria-current="true">Alle</a>' in kx
    assert kx.count('<details class="kx-row') == 2
    assert "Von wem · Wann" in kx
    assert " style=" not in r.text                                 # CSP (Plan A1)
    cross_row = kx.split('<details class="kx-row is-cross', 1)[1].split("</details>", 1)[0]
    assert "⇄ Beta" in cross_row and '<span class="rel-label" title="mentions">mentions</span>' in cross_row
    assert "<b>Ereignis</b>" in cross_row and "<b>Begründung</b>" in cross_row
    assert f'href="/entities/{ids["q1"]}"' in cross_row and "Stand zu diesem Zeitpunkt ↗" in cross_row
    r = await _get(client_factory, seed_user, mint_session, f"{base}?kanten=cross")
    kx = r.text.split('id="kanten"', 1)[1].split("</section>", 1)[0]
    assert kx.count('<details class="kx-row') == 1 and "Gegenüber" in kx
    assert "1 Kante</p>" in kx


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_empty_filter_names_the_filter_and_offers_reset(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    ids = await _detail_scene(seed_node, seed_edge, seed_event)
    r = await _get(client_factory, seed_user, mint_session,
                   f"/projects/{ids['P']}?kanten=curator")
    assert "Keine Kanten für „Vom Kurator“" in r.text
    assert f'<a href="/projects/{ids["P"]}#kanten">Alle Kanten zeigen</a>' in r.text


@pytest.mark.asyncio
async def test_more_edges_in_steps_of_fifty(pool, client_factory, seed_user, mint_session,
                                            seed_node, seed_edge, seed_event):
    ids = await _detail_scene(seed_node, seed_edge, seed_event)
    for i in range(110):
        n = await seed_node(kind="note", title=f"Notiz {i}")
        await seed_edge(ids["p1"], n, label="mentions")
    base = f"/projects/{ids['P']}"
    r = await _get(client_factory, seed_user, mint_session, base)
    assert r.text.count('<details class="kx-row') == 50
    assert f'50 von 112 Kanten · <a href="{base}?n=100#kanten-alle">weitere 50 laden</a>' in r.text
    r = await _get(client_factory, seed_user, mint_session, f"{base}?n=100")
    assert r.text.count('<details class="kx-row') == 100
    assert f'100 von 112 Kanten · <a href="{base}?n=150#kanten-alle">alle laden</a>' in r.text
    r = await _get(client_factory, seed_user, mint_session, f"{base}?n=150")
    assert r.text.count('<details class="kx-row') == 112 and "112 Kanten</p>" in r.text
    r = await _get(client_factory, seed_user, mint_session, f"{base}?kanten=cross&n=quatsch")
    assert r.text.count('<details class="kx-row') == 1


@pytest.mark.asyncio
async def test_compact_feed_without_day_summaries(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    ids = await _detail_scene(seed_node, seed_edge, seed_event)
    for i in range(9):
        await seed_event(ids["p2"], event_type="node_updated", actor=f"agent-{i}")
    r = await _get(client_factory, seed_user, mint_session, f"/projects/{ids['P']}")
    feed = r.text.split('id="pd-feed-h"', 1)[1].split("</section>", 1)[0]
    assert feed.count('class="fc-row') == 8                      # at most 8 groups
    assert '<p class="fx-day">Heute</p>' in feed
    assert f'href="/pulse?projekt={ids["P"]}#verlauf">ganzer Verlauf im Puls →' in feed
    assert "feed-summary" not in r.text and "segbar-seg bd-" not in r.text
    assert "<details" not in feed                                 # without an expander


@pytest.mark.asyncio
async def test_ego_marks_and_legend(client_factory, seed_user, mint_session, seed_node):
    p = await seed_node(kind="project", title="Alpha")
    r = await _get(client_factory, seed_user, mint_session, f"/projects/{p}")
    assert f'data-ego-focus="{p}" data-ego-marks="1"' in r.text
    assert "Lila = neu seit dir" in r.text and "farbige Kante = anderes Projekt" in r.text
    assert f'<a class="ego-full" href="/graph?focus={p}&depth=2">Im Voll-Graph ↗</a>' in r.text


@pytest.mark.asyncio
async def test_detail_reads_the_marker_without_moving_it(
        pool, client_factory, seed_user, mint_session, seed_node):
    p = await seed_node(kind="project", title="Alpha")
    uid = await seed_user()
    async with pool.acquire() as conn:
        now = await conn.fetchval("SELECT now()")
        await conn.execute("UPDATE users SET pulse_seen_prev = $1, pulse_seen_last = $1 "
                           "WHERE id = $2::uuid", now - timedelta(days=2), uid)
    async with client_factory({COOKIE_NAME: await mint_session(uid), "ocellio_lang": "de"}) as c:
        assert (await c.get(f"/projects/{p}")).status_code == 200
        assert (await c.get("/projects")).status_code == 200
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT pulse_seen_prev, pulse_seen_last FROM users "
                                  "WHERE id = $1::uuid", uid)
    assert row["pulse_seen_prev"] == row["pulse_seen_last"] == now - timedelta(days=2)


@pytest.mark.asyncio
async def test_secret_never_reaches_the_project_pages(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    ids = await _detail_scene(seed_node, seed_edge, seed_event)
    secret = await seed_node(kind="secret", title="Signing-Key Staging")
    await seed_edge(secret, ids["P"], label="part_of")
    await seed_edge(ids["p1"], secret, label="depends_on")
    await seed_edge(secret, ids["q1"], label="mentions")
    await seed_event(secret, event_type="node_created", actor="a1")
    for path in ("/projects", f"/projects/{ids['P']}", f"/projects/{ids['P']}?kanten=cross",
                 f"/projects/{ids['P']}?kanten=neu"):
        r = await _get(client_factory, seed_user, mint_session, path, is_admin=True)
        assert r.status_code == 200
        assert "Signing-Key" not in r.text and secret not in r.text, path
    r = await _get(client_factory, seed_user, mint_session, f"/projects/{ids['P']}",
                   is_admin=True)
    stats = r.text.split('class="pd-stats"', 1)[1].split("</section>", 1)[0]
    assert re.findall(r'<span class="pd-stat-n">([^<]+)</span>', stats)[1] == "1"


@pytest.mark.asyncio
async def test_kind_chips_expand_to_their_members(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    p = await seed_node(kind="project", title="Alpha")
    d1 = await _member(seed_node, seed_edge, p, "Doku Eins")
    await _member(seed_node, seed_edge, p, "Doku Zwei")
    r = await _get(client_factory, seed_user, mint_session, f"/projects/{p}")
    chip = r.text.split('<details class="pd-kind">', 1)[1].split("</details>", 1)[0]
    assert 'document <span class="pd-kind-n">2</span>' in chip
    assert f'<a href="/entities/{d1}">Doku Eins</a>' in chip
