"""a46 (audit F064, WP-5): kind_palette.py is the single palette source for
the graph legend, the D3 graph and the ego graph.

Previously the palettes lived three times in the code: pages._GRAPH_KINDS (legend),
TYPE_COLORS/TYPE_INITIALS in graph.js, PALETTE/INITIALS in ego.js — and had
already drifted apart (commit was missing in the legend and ego.js). Now
the server renders the palette into data attributes (CSP: no inline script), the modules
read it there. The CSS mirrors (.kdot/.kbadge/.ego-node/.kf-*) remain, CSS
cannot import Python (test_kind_palette.py).

a46 left commit (GitHub App) unthemed in the legend, the ego graph has themed
it since a44 („H", kind colour); a47 (PR-6) decides: commit also gets
the legend row — one palette, all kinds (reversible via
_LEGEND_DEFERRED, only the legend).
"""
from __future__ import annotations

import html
import json
import re
from pathlib import Path

import pytest

import ocellio.web
from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web import kind_palette, pages
from ocellio.web.kind_palette import GRAPH_KINDS, KIND_COLORS, KIND_INITIALS

_STATIC = Path(ocellio.web.__file__).parent / "static"


def _attr_json(text: str, name: str) -> dict:
    m = re.search(rf"{name}='([^']*)'", text)
    assert m, name
    return json.loads(html.unescape(m.group(1)))


def test_one_palette_three_views():
    assert kind_palette.graph_palette() == {k: [KIND_INITIALS[k], c]
                                            for k, c in KIND_COLORS.items()}
    assert kind_palette.ego_initials() == KIND_INITIALS            # commit since a44
    # a47: every palette kind in the legend too, commit included
    assert [k for k, _i, _c in GRAPH_KINDS] == list(KIND_COLORS)
    assert all(KIND_COLORS[k] == c and KIND_INITIALS[k] == i for k, i, c in GRAPH_KINDS)


def test_pages_has_no_own_legend_palette():
    assert not hasattr(pages, "_GRAPH_KINDS")
    assert pages.GRAPH_KINDS is kind_palette.GRAPH_KINDS


def test_no_palette_mirror_in_the_graph_scripts():
    for name in ("graph-core.js", "graph-render.js", "ego.js"):
        src = (_STATIC / name).read_text(encoding="utf-8")
        assert not re.findall(r"#[0-9a-fA-F]{6}", src), name
        assert not re.search(r'\bconcept: "C"', src), name


@pytest.mark.asyncio
async def test_graph_page_renders_the_palette(client_factory, seed_user, mint_session):
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/graph")
    assert r.status_code == 200
    container = r.text[r.text.index('id="graph-container"'):]
    assert _attr_json(container, "data-kind-palette") == kind_palette.graph_palette()
    legend = re.findall(r'data-kind-filter="([^"]+)"', r.text)
    assert legend == [k for k, _i, _c in GRAPH_KINDS]
    assert "style=" not in r.text


@pytest.mark.asyncio
async def test_ego_root_carries_the_ego_palette(client_factory, seed_user, mint_session,
                                                seed_node, seed_edge):
    tok = await mint_session(await seed_user())
    a = await seed_node(title="Ego-Palette")
    # Entity v3 (a44): without a visible edge no neighbourhood; the
    # neighbourhood is open on desktop (class="ego ego-pin").
    await seed_edge(a, await seed_node(title="Ego-Nachbar"), label="depends_on")
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get(f"/entities/{a}")
    assert r.status_code == 200
    start = r.text.index('<details class="ego')
    root = r.text[start:r.text.index(">", start)]
    assert f'data-ego-focus="{a}"' in root
    assert _attr_json(root, "data-ego-kinds") == kind_palette.ego_initials()
