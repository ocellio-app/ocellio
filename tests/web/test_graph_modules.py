"""a46: graph.js as namespace modules without a behavior change (task 06aa5041,
plan Puls v3 A7/C/D, audit F039).

The former IIFE graph.js (908 lines, 13 closure variables) is split by
responsibility; the state lives on window.ocellioGraph.state. The
load order in graph.html is part of the contract: graph-core.js creates the
namespace and must load first, graph.js starts and comes last. The
behavior itself is checked by the browser test net (tests/e2e/test_graph*.py).
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

import ocellio.web
from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web.templates import ASSET_V

_STATIC = Path(ocellio.web.__file__).parent / "static"

GRAPH_MODULES = ["graph-core.js", "graph-hulls.js", "graph-labels.js", "graph-render.js",
                 "graph-panel.js", "graph-legend.js", "graph-time.js", "graph-feed.js",
                 "graph.js"]   # a47: +3 (graph-labels.js: review a47)
_SCRIPT = re.compile(r'<script src="/assets/[^/"]+/([^"]+)"></script>')


def test_static_files_stay_under_700_lines():
    """Acceptance criterion task 06aa5041: no file under static/ over 700 lines."""
    long = {f.name: n for f in _STATIC.rglob("*") if f.suffix in (".js", ".css")
            if (n := len(f.read_text(encoding="utf-8").splitlines())) > 700}
    assert long == {}


@pytest.mark.asyncio
async def test_graph_page_loads_the_modules_in_order(client_factory, seed_user,
                                                     mint_session):
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/graph")
        assert r.status_code == 200
        scripts = _SCRIPT.findall(r.text)
        # d3 first, then the modules; base.html adds its own scripts around them
        start = scripts.index("d3.v7.min.js")
        assert scripts[start:start + 1 + len(GRAPH_MODULES)] == ["d3.v7.min.js",
                                                                 *GRAPH_MODULES]
        for name in GRAPH_MODULES:
            js = await c.get(f"/assets/{ASSET_V}/{name}")
            assert js.status_code == 200, name
    assert "style=" not in r.text


def test_modules_share_one_namespace():
    """Only graph-core.js creates window.ocellioGraph; the others attach
    to it. No file holds graph state as a closure variable any more."""
    for name in GRAPH_MODULES:
        src = (_STATIC / name).read_text(encoding="utf-8")
        creates = "window.ocellioGraph = {}" in src
        assert creates is (name == "graph-core.js"), name
        assert "var G = window.ocellioGraph" in src, name
        for state in ("sim", "graphData", "currentContext", "view", "selectedId",
                      "trail", "feedEvents", "curEventIdx", "pendingSelectId",
                      "focusId", "asOf", "egoDepth"):
            assert not re.search(rf"^  var {state}\b", src, re.M), (name, state)


def test_graph_comments_name_graph_css():
    """Audit F039 (WP-7): the header comment still mentioned "app.css classes" —
    the graph classes have been in graph.css since a39."""
    for name in GRAPH_MODULES:
        assert "app.css" not in (_STATIC / name).read_text(encoding="utf-8"), name
    assert "graph.css classes" in (_STATIC / "graph-core.js").read_text(encoding="utf-8")
