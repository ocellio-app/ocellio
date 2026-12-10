"""Knowledge page (S5-C task 3) — GET /entities, new on the shell: one search,
server-side kind chips + context selector, hit cards with mark highlight,
pagination (page X of Y, filter-preserving), "Zuletzt geändert" landing.

Replaces tests/web/test_entities_ui.py. Intents preserved from it, moved here:
search highlight + counter, mark XSS whitelist (critical), kind/context filter,
secret exclusion, empty states, asset wiring. Obsolete (dropped without replacement): the
client-sort table (ent-table/cl-sort), connections/created columns and the
show_tasks toggle (tasks are now a normal kind, filterable via chip).
"""
from pathlib import Path

import pytest

from ocellio.auth.sessions import COOKIE_NAME


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin German wording (task 06b09311); English is covered by the catalog."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)


# static/ root as in test_asset_version — independent of the CWD (the former
# CWD-relative open("src/…") broke as soon as pytest ran from another directory).
_STATIC = Path(__file__).resolve().parents[2] / "src" / "ocellio" / "web" / "static"


@pytest.mark.asyncio
async def test_landing_shows_zuletzt_geaendert(client_factory, seed_user,
                                               mint_session, seed_node):
    """Before the first input: "Zuletzt geändert" (top-10 browse), no
    client-sort table any more."""
    uid = await seed_user()
    tok = await mint_session(uid)
    await seed_node(kind="concept", title="Alpha", context="dev")
    await seed_node(kind="fact", title="Beta", context="dev")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get("/entities")
    assert r.status_code == 200
    assert "Zuletzt geändert" in r.text
    assert "Alpha" in r.text and "Beta" in r.text
    # the old sortable table is dead
    assert 'id="ent-table"' not in r.text and "data-sortable" not in r.text


@pytest.mark.asyncio
async def test_kind_chips_are_server_side_links_with_counts(client_factory, seed_user,
                                                            mint_session, seed_node):
    """Kind chips from the facets: links (no data-kind-chip JS), with counters,
    "Alle" leads back to /entities."""
    uid = await seed_user()
    tok = await mint_session(uid)
    await seed_node(kind="concept", title="C1", context="dev")
    await seed_node(kind="concept", title="C2", context="dev")
    await seed_node(kind="fact", title="F1", context="ops")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get("/entities")
    assert 'href="/entities?kind=concept"' in r.text
    assert 'href="/entities?kind=fact"' in r.text
    assert "data-kind-chip" not in r.text          # no client chip JS any more
    assert 'class="chip-n"' in r.text               # counter rendered


@pytest.mark.asyncio
async def test_kontext_selector_markup(client_factory, seed_user, mint_session, seed_node):
    """Context selector in the v2.1 pattern (data-menu/sel-panel), "Alle Kontexte" +
    one entry per context with counter."""
    uid = await seed_user()
    tok = await mint_session(uid)
    await seed_node(kind="concept", title="C1", context="dev")
    await seed_node(kind="concept", title="C2", context="ops")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get("/entities")
    assert 'data-menu="kontext"' in r.text and "sel-panel" in r.text
    assert "Alle Kontexte" in r.text
    assert 'href="/entities?kontext=dev"' in r.text
    assert 'href="/entities?kontext=ops"' in r.text


@pytest.mark.asyncio
async def test_kind_chip_filters_and_paginates(client_factory, seed_user,
                                               mint_session, seed_node):
    """A kind chip filters server-side; with >25 hits page 2 is reachable via
    the filter-preserving pager."""
    uid = await seed_user()
    tok = await mint_session(uid)
    for i in range(26):
        await seed_node(kind="concept", title=f"Konzept {i:02d}", context="dev")
    await seed_node(kind="fact", title="Andere Art", context="dev")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r1 = await c.get("/entities?kind=concept")
        r2 = await c.get("/entities?kind=concept&seite=2")
    assert "26 Treffer" in r1.text
    assert "Andere Art" not in r1.text              # fact herausgefiltert
    assert "Seite 1 von 2" in r1.text
    # prev/next keep the kind filter
    assert 'href="/entities?kind=concept&amp;seite=2"' in r1.text
    assert "Seite 2 von 2" in r2.text
    assert 'href="/entities?kind=concept"' in r2.text   # "Zurück" → page 1


@pytest.mark.asyncio
async def test_search_highlight_and_result_count(client_factory, seed_user,
                                                 mint_session, seed_node):
    uid = await seed_user()
    tok = await mint_session(uid)
    await seed_node(kind="task", title="Zeppelin maintenance task")
    await seed_node(kind="concept", title="Zeppelin flight notes")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get("/entities?q=zeppelin")
    # ts_headline highlight in the title; hit row with counter
    assert "<mark>Zeppelin</mark> maintenance task" in r.text
    assert "<mark>Zeppelin</mark> flight notes" in r.text
    assert "Treffer</b><span class=\"wx-rl-q\"> für" in r.text   # v3: bold number (§5.2 B)


@pytest.mark.asyncio
async def test_search_mark_whitelist_keeps_xss_escaped(client_factory, seed_user,
                                                       mint_session, seed_node):
    """XSS edge: ts_headline runs over the RAW title (unescaped source text),
    _render_title escapes every fragment and only lets the <mark> markers through."""
    uid = await seed_user()
    tok = await mint_session(uid)
    await seed_node(kind="concept", title='<script>alert(1)</script> nebula chart')
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get("/entities?q=nebula")
    assert "<script>alert(1)</script>" not in r.text
    assert "&lt;script&gt;" in r.text
    assert "<mark>nebula</mark>" in r.text


@pytest.mark.asyncio
async def test_search_respects_kind_and_kontext(client_factory, seed_user,
                                               mint_session, seed_node):
    uid = await seed_user()
    tok = await mint_session(uid)
    await seed_node(kind="concept", title="Krypton study", context="dev")
    await seed_node(kind="task", title="Krypton chore", context="ops")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r_kind = await c.get("/entities?q=krypton&kind=concept")
        r_ctx = await c.get("/entities?q=krypton&kontext=ops")
    assert "study" in r_kind.text and "chore" not in r_kind.text
    assert "chore" in r_ctx.text and "study" not in r_ctx.text


@pytest.mark.asyncio
async def test_active_filters_render_as_removable_tokens(client_factory, seed_user,
                                                        mint_session, seed_node):
    uid = await seed_user()
    tok = await mint_session(uid)
    await seed_node(kind="concept", title="Krypton study", context="dev")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get("/entities?q=krypton&kind=concept&kontext=dev")
    assert "filter-active" in r.text
    # each token removes exactly its param (the others are kept)
    assert 'href="/entities?kind=concept&amp;kontext=dev"' in r.text   # remove q
    assert 'href="/entities?q=krypton&amp;kontext=dev"' in r.text      # remove kind
    assert 'href="/entities?q=krypton&amp;kind=concept"' in r.text     # remove kontext


@pytest.mark.asyncio
async def test_excludes_secrets(client_factory, seed_user, mint_session, seed_node):
    uid = await seed_user()
    tok = await mint_session(uid)
    await seed_node(kind="secret", title="Obsidian vault key", body="sk-obsidian")
    await seed_node(kind="concept", title="Obsidian notes")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get("/entities?q=obsidian")
    assert "notes" in r.text
    assert "vault key" not in r.text and "sk-obsidian" not in r.text


@pytest.mark.asyncio
async def test_project_color_dot_on_linked_hit(client_factory, seed_user,
                                              mint_session, seed_node, seed_edge):
    """A hit of a node linked via part_of carries the project colour class
    (pjb-N) for the colour dot; orphans do not."""
    uid = await seed_user()
    tok = await mint_session(uid)
    proj = await seed_node(kind="project", title="Projekt Alpha", context="dev")
    linked = await seed_node(kind="concept", title="Verknüpft", context="dev")
    await seed_edge(linked, proj, label="part_of")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get("/entities?q=verknüpft")
    assert "pjb-" in r.text and "pj-dot" in r.text


@pytest.mark.asyncio
async def test_empty_states_and_tokens_link(client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r_list = await c.get("/entities")
        r_search = await c.get("/entities?q=xyzzy")
    # Empty-graph landing: German empty state with /tokens link
    assert "Noch kein Wissen im Graphen" in r_list.text
    assert 'href="/settings/agents"' in r_list.text
    # Search without hits: its own German empty state
    assert "Keine Treffer" in r_search.text


@pytest.mark.asyncio
async def test_recently_viewed_wiring(client_factory, seed_user, mint_session, seed_node):
    """"Zuletzt angesehen": knowledge.js wired, the section is hidden
    before JS (hidden), the entity page pushes via data attribute."""
    uid = await seed_user()
    tok = await mint_session(uid)
    nid = await seed_node(kind="concept", title="Sichtbar", context="dev")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r_wissen = await c.get("/entities")
        r_detail = await c.get(f"/entities/{nid}?raw=1")
    assert "/knowledge.js" in r_wissen.text
    assert 'id="wsn-seen"' in r_wissen.text and "hidden" in r_wissen.text
    # The entity page carries the data attributes for the localStorage push
    assert f'data-entity-id="{nid}"' in r_detail.text
    assert 'data-entity-title="Sichtbar"' in r_detail.text
    assert "/knowledge.js" in r_detail.text


@pytest.mark.asyncio
async def test_no_inline_style_on_wissen_page(client_factory, seed_user,
                                             mint_session, seed_node):
    """CSP: the page must not carry an inline style= (all dimensions as classes)."""
    uid = await seed_user()
    tok = await mint_session(uid)
    await seed_node(kind="concept", title="Alpha", context="dev")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get("/entities?q=alpha")
    assert "style=" not in r.text


@pytest.mark.asyncio
async def test_capped_result_count(client_factory, seed_user, mint_session, seed_node):
    """Exhausted fuse window (200) → "200+ Treffer" instead of an exact number."""
    uid = await seed_user()
    tok = await mint_session(uid)
    for i in range(205):
        await seed_node(kind="concept", title=f"Kappung Eintrag {i}", context="dev")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get("/entities?q=kappung")
    assert "200+ Treffer" in r.text


# ── S5-C Task 5: Entity-Detail — deutsche Attribut-Zeilen + Bottom-Sheet ─────

@pytest.mark.asyncio
async def test_attributes_render_as_dt_dd_not_json_pre(client_factory, seed_user,
                                                       mint_session, seed_node, pool):
    """Attributes appear as German dt/dd rows, not as a raw JSON dump.
    A known key is translated (priority→Priorität), an unknown one stays raw."""
    import json
    uid = await seed_user()
    tok = await mint_session(uid)
    nid = await seed_node(kind="concept", title="Mit Attributen", context="dev")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET properties=$1::jsonb WHERE id=$2::uuid",
                           json.dumps({"priority": "high", "wobble": "x"}), nid)
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get(f"/entities/{nid}?raw=1")
    assert r.status_code == 200
    assert 'class="attr-list"' in r.text
    assert "Priorität" in r.text and "high" in r.text     # translated
    assert "wobble" in r.text                              # raw key verbatim
    # the old dump produced with json.dumps(indent=2) must no longer be there
    assert '"priority": "high"' not in r.text


@pytest.mark.asyncio
async def test_connection_rows_have_sheet_trigger_and_dialog(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    """Every connection row carries an ⓘ button (data-peer-id), the page has
    a reusable <dialog class="sheet"> and loads sheet.js."""
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(kind="concept", title="Quelle", context="dev")
    b = await seed_node(kind="concept", title="Ziel", context="dev")
    await seed_edge(a, b, label="relates_to")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get(f"/entities/{a}?raw=1")
    assert r.status_code == 200
    assert 'class="sheet-trigger"' in r.text
    assert f'data-peer-id="{b}"' in r.text
    assert 'dialog class="sheet"' in r.text
    assert "/sheet.js" in r.text
    # sheet.js talks to the existing preview endpoint
    assert "/api/entities/" in (_STATIC / "sheet.js").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_html_lang_follows_the_ui_language(client_factory, seed_user, mint_session, seed_node):
    """The base template carries the UI language: en by default, de via cookie."""
    uid = await seed_user()
    tok = await mint_session(uid)
    await seed_node(kind="concept", title="X", context="dev")
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/entities")
    assert '<html lang="en">' in r.text
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        de = await c.get("/entities")
    assert '<html lang="de">' in de.text


@pytest.mark.asyncio
async def test_absurd_seite_returns_last_page_not_500(client_factory, seed_user,
                                                      mint_session, seed_node):
    """int8 overflow guard (final review): `seite=10^18` flows as OFFSET into
    a bigint parameter — unclamped → asyncpg DataError → 500. pages.py
    clamps while parsing (min 1e6) AND knowledge_data to the last real page →
    200 with the real hits instead of an empty page."""
    uid = await seed_user()
    tok = await mint_session(uid)
    for i in range(3):
        await seed_node(kind="concept", title=f"Seite-Ende {i}", context="dev")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get("/entities?kind=concept&seite=999999999999999999")
    assert r.status_code == 200           # no 500 from int8 overflow
    assert "Seite-Ende" in r.text         # last real page shows hits


@pytest.mark.asyncio
async def test_secret_detail_omits_zuletzt_angesehen_marker(
        client_factory, seed_user, mint_session, seed_node):
    """Secret detail page (admin-visible only) must NOT emit the "Zuletzt angesehen"
    marker (data-entity-id, which knowledge.js reads) — otherwise the secret title
    would persist in localStorage. A normal page still emits
    it (control)."""
    uid = await seed_user(is_admin=True)   # only an admin sees secret detail
    tok = await mint_session(uid)
    secret = await seed_node(kind="secret", title="Tresorwort", context="dev")
    normal = await seed_node(kind="concept", title="Offen", context="dev")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r_secret = await c.get(f"/entities/{secret}")
        r_normal = await c.get(f"/entities/{normal}")
    assert r_secret.status_code == 200
    # The title may legitimately appear in <title>/<h1> (admin sees the page) —
    # ONLY the data-entity-* marker that knowledge.js pushes into localStorage is forbidden.
    assert "data-entity-id" not in r_secret.text       # no recording marker
    assert "data-entity-title" not in r_secret.text
    assert f'data-entity-id="{normal}"' in r_normal.text        # normal: Marker da
    assert 'data-entity-title="Offen"' in r_normal.text
