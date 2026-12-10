"""S5-C task 6 — ego graph module (touch-first, radial) + embeddings.

Covers four contracts:
  1. Markup embedding: entity page (since Puls v3 §5.5, a44) and project page
     desktop = open (ego-pin + open); the entity with the legend "Mitte = diese
     Entität".
  2. ego.js contract: fetch /api/graph?focus=&depth=2, createElementNS, NO
     innerHTML/style, "+N weitere im Voll-Graph", empty state "Noch keine
     Verbindungen.".
  3. /api/graph?focus=&depth=2 payload carries exactly the fields the
     radial module styles on (id/kind per node, source/target per edge).
  4. §5.2 footnote of the design spec is removed.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web.templates import ASSET_V

_STATIC = Path(__file__).resolve().parents[2] / "src" / "ocellio" / "web" / "static"


def _ego_block(text: str) -> str:
    """Slice the rendered <details class="ego"> … </details> block."""
    start = text.index('class="ego')
    rest = text[start:]
    return rest[: rest.index("</details>") + len("</details>")]


# --- 1. Embedding markup ----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_entity_page_embeds_open_ego_with_legend(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Ego host")
    # a44 review: without a visible edge there is no (empty) neighborhood.
    await seed_edge(a, await seed_node(title="Ego peer"), label="depends_on")
    async with client_factory({COOKIE_NAME: tok}) as cl:
        r = await cl.get(f"/entities/{a}")
    assert r.status_code == 200
    block = _ego_block(r.text)
    # Spec §5.5: neighborhood in the right column, open on desktop
    assert '<details class="ego ego-pin"' in r.text
    assert " open" in r.text[r.text.index('class="ego'):r.text.index("ego-body")]
    assert "Mitte = diese Entität" in block
    assert f'data-ego-focus="{a}"' in block
    assert 'class="ego-svg"' in block
    assert "Nachbarschaft" in block
    # ego.js is loaded, and the "Im Voll-Graph öffnen" CTA keeps the old href
    assert f"/assets/{ASSET_V}/ego.js" in r.text
    assert (f'href="/graph?focus={a}&depth=2"' in block
            or f'href="/graph?focus={a}&amp;depth=2"' in block)


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_projekt_page_embeds_open_ego_column(
        client_factory, seed_user, mint_session, seed_node):
    uid = await seed_user()
    tok = await mint_session(uid)
    proj = await seed_node(kind="project", title="EgoProj")
    async with client_factory({COOKIE_NAME: tok}) as cl:
        r = await cl.get(f"/projects/{proj}")
    assert r.status_code == 200
    block = _ego_block(r.text)
    # desktop-open: ego-pin + the open attribute
    assert "ego-pin" in block
    assert " open" in r.text[r.text.index('class="ego'):r.text.index("ego-body")]
    assert f'data-ego-focus="{proj}"' in block
    assert "◎ Nachbarschaft" in block               # keeps the CTA label
    assert f"/assets/{ASSET_V}/ego.js" in r.text


@pytest.mark.asyncio
async def test_no_inline_style_in_ego_markup_both_pages(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    """CSP: ego.js builds the SVG client-side — NO style= in the rendered markup."""
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Node A")
    await seed_edge(a, await seed_node(title="Node A2"), label="depends_on")
    proj = await seed_node(kind="project", title="Proj B")
    async with client_factory({COOKIE_NAME: tok}) as cl:
        re_ = await cl.get(f"/entities/{a}")
        rp = await cl.get(f"/projects/{proj}")
    assert "style=" not in _ego_block(re_.text)
    assert "style=" not in _ego_block(rp.text)


# --- 2. ego.js contract -------------------------------------------------------


@pytest.mark.asyncio
async def test_ego_js_served_and_contract(client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as cl:
        r = await cl.get(f"/assets/{ASSET_V}/ego.js")
    assert r.status_code == 200
    src = r.text
    # radial from the existing ego endpoint, depth 2
    assert "/api/graph?focus=" in src
    assert "depth=2" in src
    # CSP-clean SVG construction, no innerHTML anywhere
    assert "createElementNS" in src
    assert "innerHTML" not in src
    # same-origin fetch
    assert 'credentials: "same-origin"' in src or "credentials:'same-origin'" in src
    # depth-2 overflow hint + empty state, through the script catalog (a91)
    assert 'ocellio.tn("%(num)s more in the full graph"' in src
    assert 'ocellio.t("No connections yet.")' in src
    # no d3 dependency
    assert "d3." not in src


def test_ego_js_under_line_budget():
    lines = (_STATIC / "ego.js").read_text().splitlines()
    assert len(lines) <= 300, f"ego.js has {len(lines)} lines (budget 300)"


# --- 3. /api/graph ego payload contract ---------------------------------------


@pytest.mark.asyncio
async def test_ego_payload_carries_fields_the_radial_module_styles_on(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    """focus/depth payload must carry id+kind per node (→ kind_palette classes /
    project pj-ring) and source/target per edge (→ radial lines)."""
    uid = await seed_user()
    tok = await mint_session(uid)
    focus = await seed_node(kind="project", title="Center")
    peer = await seed_node(kind="concept", title="Peer")
    await seed_edge(focus, peer, label="relates_to")
    async with client_factory({COOKIE_NAME: tok}) as cl:
        r = await cl.get(f"/api/graph?focus={focus}&depth=2")
    data = r.json()
    assert data["meta"]["focus"] == focus and data["meta"]["depth"] == 2
    by_id = {n["id"]: n for n in data["nodes"]}
    assert by_id[focus]["kind"] == "project"        # pj-ring source
    assert by_id[peer]["kind"] == "concept"         # kind_palette class source
    assert {"id", "title", "kind"} <= set(by_id[focus])
    e = data["edges"][0]
    assert {"source", "target", "relation"} <= set(e)
    assert e["source"] == focus and e["target"] == peer


def test_ego_initials_have_one_size_for_both_pages():
    """Sign-off a43/a44 ("nothing readable below 12 px, as rendered"): a43
    enlarged the initials only on the project page (.pd-ego, 15/17
    units), on the entity page 11 units remained = 7.9–9.6 px. One
    rule in components.css now applies to both pages."""
    static = Path(__file__).resolve().parents[2] / "src" / "ocellio" / "web" / "static"
    comp = (static / "components.css").read_text(encoding="utf-8")
    assert re.search(r"\.ego-initial \{[^}]*font-size: 15px", comp)
    assert re.search(r"@media \(max-width: 767px\) \{ \.ego-initial \{ font-size: 17px; \} \}", comp)
    for sheet in static.glob("*.css"):
        assert not re.search(r"\.(pd|ed)-ego \.ego-initial \{[^}]*font-size",
                             sheet.read_text(encoding="utf-8")), sheet.name
