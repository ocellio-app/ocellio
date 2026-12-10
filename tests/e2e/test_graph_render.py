"""/graph as the graph modules draw it: nodes, edges and hulls follow the
payload and the kind palette, the legend filters are pure visibility
toggles, every re-render fits the drawing into the canvas, the meta block,
hover tooltips, the empty and the error state, the context select (filled
once, one reload per switch) and the ego focus pin. Written for a46 against
the v1 drawing, moved to the Graph v3 anatomy with a47 (Spec §5.6).
"""
from __future__ import annotations

import re

from playwright.sync_api import expect

from e2e_stack import page_problems
from graph_net import (NODE, classes, edge_snapshot, edges_label, graph_api, graph_requests,
                       is_graph, load, mouse, node_snapshot, nodes_label, rerender,
                       root_transform, settle, wheel_zoom, zoom_k)
from ocellio.web.kind_palette import KIND_COLORS, KIND_INITIALS


def _radius(n: dict) -> float:
    if n["kind"] == "project":
        return 17
    if n["quiet"] is True:
        return 5
    return 9 + min(n["edge_count"], 6) * 1.2


def _label(title: str) -> str:
    return title[:27] + "…" if len(title) > 28 else title


def test_nodes_edges_and_hulls_follow_the_payload(open_page, demo_stack):
    page, watch = open_page()
    data = load(page)
    assert {n["kind"] for n in data["nodes"]} <= KIND_COLORS.keys()
    assert "commit" in {n["kind"] for n in data["nodes"]}
    snap = node_snapshot(page)
    assert [g["id"] for g in snap] == [n["id"] for n in data["nodes"]]
    for n, g in zip(data["nodes"], snap):
        c = classes(g)
        project, quiet = n["kind"] == "project", n["quiet"] is True and n["kind"] != "project"
        assert g["stroke"] == KIND_COLORS[n["kind"]], n["kind"]
        assert float(g["r"]) == _radius(n)
        assert ("is-project" in c) is project and ("is-new" in c) is (n["is_new"] is True)
        assert ("is-quiet" in c) is quiet
        if project:
            assert f"pjb-{n['pj_idx']}" in c
        assert g["initial"] == (None if quiet else KIND_INITIALS[n["kind"]])
        assert g["label"] == (None if project or quiet else _label(n["title"]))
        assert g["glow"] is g["ring"] is (n["is_new"] is True)
        assert g["halo"] is False and g["display"] == ""
    by_id = {n["id"]: n for n in data["nodes"]}
    edges = edge_snapshot(page)
    assert len(edges) == len(data["edges"])
    assert any(e["valid_to"] for e in data["edges"])       # timeline: ended edges ride along
    for e, line in zip(data["edges"], edges):
        c = set(line["cls"].split())
        if e["cross"] is True:
            assert c == {"g-edge", "is-cross", f"pjb-{by_id[e['target']]['pj_idx']}"}
            assert line["dash"] == "6px, 4px"
        else:
            assert c == ({"g-edge", "is-new"} if e["is_new"] is True else {"g-edge"})
        # "now": only edges without valid_to are on screen
        assert line["display"] == ("none" if e["valid_to"] else "")
    # acceptance q6 (ADR 06ac77fd): edges carry no arrowheads, as in the Spec —
    # no <marker> (v1 hung "arrowhead" on every edge) and no marker-* on a line
    assert page.evaluate("""() => document.querySelectorAll('#graph-svg marker').length
      + Array.from(document.querySelectorAll('#graph-svg line.g-edge')).filter(l => {
          const s = getComputedStyle(l);
          return [s.markerStart, s.markerMid, s.markerEnd].some(v => v && v !== 'none'); })
        .length""") == 0
    # review a47: title and count sit in the caption layer above the nodes
    # (a second link to the project, out of the tab order)
    hulls = page.evaluate("""() => Array.from(document.querySelectorAll('#graph-svg a.g-hull'))
      .map(a => { const pid = a.getAttribute('data-project');
        const cap = document.querySelector('#graph-svg a.g-hull-label[data-project="' + pid + '"]');
        return [pid, a.getAttribute('href'), a.getAttribute('class'),
                cap.querySelector('.g-hull-t').textContent, cap.querySelector('.g-hull-n').textContent,
                cap.getAttribute('href'), cap.getAttribute('tabindex')]; })""")
    members = {}
    for n in data["nodes"]:
        if n["project_id"]:
            members[n["project_id"]] = members.get(n["project_id"], 0) + 1
    projects = [p for p in data["meta"]["projects"] if members.get(p["id"])]
    assert [h[0] for h in hulls] == [p["id"] for p in projects]
    for p, h in zip(projects, hulls):
        assert h[1] == f"/projects/{p['id']}" and h[3] == p["title"]
        assert set(h[2].split()) == {"g-hull", f"pjb-{p['pj_idx']}"} | (
            set() if p["has_new"] else {"is-calm"})
        assert h[4] == nodes_label(members[p['id']])
        assert (h[5], h[6]) == (h[1], "-1")
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_legend_lists_the_palette_kinds_as_filters(open_page, demo_stack):
    page, _ = open_page()
    load(page)
    rows = page.evaluate("""() => Array.from(document.querySelectorAll(
      '#graph-legend .graph-kind-row:has([data-kind-filter])')).map(r => {
        const cb = r.querySelector('input'), c = r.querySelector('circle'),
              t = r.querySelector('svg text');
        return [cb.getAttribute('data-kind-filter'), cb.className, cb.checked,
                c.getAttribute('fill'), c.getAttribute('stroke'), t.textContent,
                t.getAttribute('fill'), r.querySelector('span').textContent]; })""")
    # the legend: every palette kind, commit included since a47 — the order is
    # the palette order
    kinds = list(KIND_COLORS)
    assert [r[0] for r in rows] == kinds
    for kind, row in zip(kinds, rows):
        c = KIND_COLORS[kind]
        assert row == [kind, f"kf-{kind}", True, c + "22", c, KIND_INITIALS[kind], c, kind]


def test_kind_filter_hides_nodes_and_their_edges_without_rerender(open_page, demo_stack):
    page, watch = open_page()
    data = load(page)
    page.locator("[data-legend-toggle]").click()
    wheel_zoom(page)
    zoomed = root_transform(page)
    page.evaluate("s => { window.__first = document.querySelector(s); }", NODE)
    page.locator("[data-kind-filter='concept']").uncheck()
    hidden = {n["id"] for n in data["nodes"] if n["kind"] == "concept"}
    assert hidden
    for n, g in zip(data["nodes"], node_snapshot(page)):
        assert g["display"] == ("none" if n["id"] in hidden else "")
    for e, line in zip(data["edges"], edge_snapshot(page)):
        shown = e["source"] not in hidden and e["target"] not in hidden and not e["valid_to"]
        assert line["display"] == ("" if shown else "none")
    # a toggle, not a re-render: same elements, zoom kept
    assert root_transform(page) == zoomed
    assert page.evaluate("s => window.__first === document.querySelector(s)", NODE)
    page.locator("[data-kind-filter='concept']").check()
    assert {g["display"] for g in node_snapshot(page)} == {""}
    assert {line["display"] for e, line in zip(data["edges"], edge_snapshot(page))
            if not e["valid_to"]} == {""}
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_relation_filters_follow_the_payload_and_survive_a_reload(open_page, demo_stack):
    page, _ = open_page()
    data = load(page)
    page.locator("[data-legend-toggle]").click()
    rels = sorted({e["relation"] for e in data["edges"]})
    box = page.locator("#graph-relation-filters")

    def boxes() -> list[list]:
        return box.evaluate("""b => Array.from(b.querySelectorAll('label')).map(l => {
          const cb = l.querySelector('input'), s = l.querySelector('span');
          return [l.className, cb.getAttribute('data-relation-filter'), cb.checked,
                  s.textContent]; })""")

    # raw relation labels (Spec §4.3), no invented spellings
    assert boxes() == [["graph-kind-row", r, True, r] for r in rels]
    box.locator("[data-relation-filter='mentions']").uncheck()
    for e, line in zip(data["edges"], edge_snapshot(page)):
        want = "none" if e["relation"] == "mentions" or e["valid_to"] else ""
        assert line["display"] == want
    # rebuilt per load, unchecked state kept for relations still present
    with graph_api(page, lambda url: "context=lab" in url) as info, rerender(page):
        page.select_option("#graph-context-filter", "lab")
    lab = info.value.json()
    lab_rels = sorted({e["relation"] for e in lab["edges"]})
    assert "mentions" in lab_rels
    assert [(b[1], b[2]) for b in boxes()] == [(r, r != "mentions") for r in lab_rels]
    for e, line in zip(lab["edges"], edge_snapshot(page)):
        assert line["display"] == ("none" if e["relation"] == "mentions" or e["valid_to"] else "")


def test_legend_is_folded_by_default_and_remembered(open_page, demo_stack):
    page, _ = open_page()
    load(page)
    legend = page.locator("#graph-legend")
    toggle = legend.locator("[data-legend-toggle]")
    # Spec §5.6: the filters stay, folded away
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(legend).to_have_class(re.compile(r"\bis-collapsed\b"))
    toggle.click()
    expect(legend).not_to_have_class(re.compile(r"is-collapsed"))
    expect(toggle).to_have_attribute("aria-expanded", "true")
    stored = "() => localStorage.getItem('ocellio-graph-legend')"
    assert page.evaluate(stored) == "expanded"
    load(page)
    expect(legend).not_to_have_class(re.compile(r"is-collapsed"))
    toggle.click()
    expect(legend).to_have_class(re.compile(r"\bis-collapsed\b"))
    assert page.evaluate(stored) == "collapsed"


_FITS = """() => {
  const svg = document.getElementById('graph-svg').getBoundingClientRect();
  return Array.from(document.querySelectorAll('#graph-svg g.gn circle.gn-c')).every(c => {
    const b = c.getBoundingClientRect();
    return b.left >= svg.left - 1 && b.right <= svg.right + 1
      && b.top >= svg.top - 1 && b.bottom <= svg.bottom + 1; });
}"""


def test_every_render_fits_the_drawing_into_the_canvas(open_page, demo_stack):
    page, _ = open_page()
    load(page)
    fit = zoom_k(page)
    assert 0 < fit <= 1.2 and page.evaluate(_FITS)
    wheel_zoom(page)
    assert zoom_k(page) != fit
    page.locator("[data-legend-toggle]").click()
    with rerender(page):
        page.select_option("#graph-context-filter", "lab")
    # a re-render starts from its own fit, not from the old zoom
    assert page.evaluate(_FITS)
    k = zoom_k(page)
    assert 0 < k <= 1.2 and root_transform(page).endswith(f"scale({k!r})")


def test_meta_block_mirrors_the_payload(open_page, demo_stack):
    page, _ = open_page()
    data = load(page)
    m = data["meta"]
    assert m["orphan_count"] > 0 and m["dropped_edges"] > 0
    rows = page.evaluate("""() => Array.from(document.getElementById('graph-meta').children)
      .map(r => [r.tagName, r.className, r.textContent])""")
    # translated labels since a47 (WP-4 F058)
    assert rows == [
        ["DIV", "graph-meta-row", f"Entities{m['total_entities']}"],
        ["DIV", "graph-meta-row", f"Edges{m['total_edges']}"],
        ["DIV", "graph-meta-row graph-meta-orphans", f"without edges{m['orphan_count']}"],
        ["DIV", "graph-meta-row graph-meta-cut", f"edges cut off{m['dropped_edges']}"],
    ]


def test_hover_tooltips_for_nodes_and_edges(open_page, demo_stack):
    page, _ = open_page()
    data = load(page)
    tip = page.locator("#graph-tooltip")
    box = page.locator("#graph-container").bounding_box()

    def lines() -> list[list[str]]:
        return tip.evaluate("t => Array.from(t.children).map(d => [d.className, d.textContent])")

    for new in (False, True):
        i = next(k for k, n in enumerate(data["nodes"]) if n["is_new"] is new)
        n = data["nodes"][i]
        node = page.locator(NODE).nth(i)
        mouse(node, "mouseenter", box["x"] + 200, box["y"] + 150)
        expect(tip).to_be_visible()
        assert lines() == [["graph-tip-strong", n["title"]],
                           ["graph-tip-sub", f"{n['kind']} · {n['context']}"],
                           ["graph-tip-sub-mt", edges_label(n["edge_count"])
                            + (" · new since you" if new else "")]]
        assert tip.evaluate("t => [t.style.left, t.style.top]") == ["214px", "164px"]
        mouse(node, "mousemove", box["x"] + 300, box["y"] + 250)
        assert tip.evaluate("t => [t.style.left, t.style.top]") == ["314px", "264px"]
        node.dispatch_event("mouseleave")
        expect(tip).to_be_hidden()
    # near the right/bottom edge the tooltip flips to the other side
    node = page.locator(NODE).first
    x, y = box["x"] + box["width"] - 5, box["y"] + box["height"] - 5
    mouse(node, "mouseenter", x, y)
    w, h, left, top = tip.evaluate(
        "t => [t.offsetWidth, t.offsetHeight, t.style.left, t.style.top]")
    # the canvas box may be fractional (grid rows); the tooltip sits within 1px
    assert abs(float(left[:-2]) - (box["width"] - 5 - w - 14)) < 1
    assert abs(float(top[:-2]) - (box["height"] - 5 - h - 14)) < 1
    node.dispatch_event("mouseleave")
    # edges: the raw relation, plus "⇄ project" on a cross edge
    k = next(k for k, e in enumerate(data["edges"]) if e["cross"] is True and not e["valid_to"])
    line = page.locator("#graph-svg line.g-edge").nth(k)
    mouse(line, "mouseenter", box["x"] + 50, box["y"] + 50)
    got = lines()
    assert got[0] == ["graph-tip-strong graph-tip-rel", data["edges"][k]["relation"]]
    assert got[1][1].startswith("⇄ ")
    line.dispatch_event("mouseleave")
    expect(tip).to_be_hidden()


# --- synthetic payloads (route): fallbacks, ego focus, empty and error state ---

_SYNTH = {
    "nodes": [
        {"id": "n-alpha", "title": "Alpha", "kind": "concept", "context": "dev",
         "edge_count": 2, "is_orphan": False},
        {"id": "n-beta", "title": "Beta", "kind": "widget", "context": "dev",
         "edge_count": 1, "is_orphan": False},
        {"id": "n-gamma", "title": "Gamma", "kind": None, "context": "lab",
         "edge_count": 1, "is_orphan": False},
        {"id": "n-delta", "title": "Delta", "kind": "decision", "context": "dev",
         "edge_count": 0, "is_orphan": True},
    ],
    "edges": [
        {"id": "e1", "source": "n-alpha", "target": "n-beta", "relation": "derived_from"},
        {"id": "e2", "source": "n-gamma", "target": "n-alpha", "relation": "depends_on"},
    ],
    "meta": {"total_entities": 4, "total_edges": 2, "orphan_count": 1, "context": None,
             "dropped_edges": 0, "focus": "n-alpha", "depth": 1},
}


def _route_graph(page, **fulfil) -> None:
    page.route(lambda url: is_graph(url), lambda route: route.fulfill(**fulfil))
    page.route(lambda url: "/api/graph/moved" in url,
               lambda route: route.fulfill(json={"since": None, "label": "Last 14 days",
                                                 "groups": [], "hidden_n": 0}))


def test_unknown_kinds_ego_focus_and_the_focus_pin(open_page, demo_stack):
    page, _ = open_page()
    _route_graph(page, json=_SYNTH)
    load(page, "/graph?focus=n-alpha&depth=1")
    snap = node_snapshot(page)
    # unknown and missing kinds: grey, "?" — the graph keeps its own fallback
    for g in snap[1:3]:
        assert (g["stroke"], g["initial"]) == ("#888", "?")
    assert snap[0]["halo"] is True and "is-focus" in classes(snap[0])
    # the focus stays pinned to the centre while the layout settles
    w, h = page.evaluate("() => [document.getElementById('graph-container').clientWidth,"
                         " document.getElementById('graph-container').clientHeight]")
    assert snap[0]["transform"] == f"translate({w / 2:g},{h / 2:g})"
    rows = page.evaluate("""() => Array.from(document.getElementById('graph-meta').children)
      .map(r => [r.tagName, r.className, r.textContent, r.getAttribute('href')])""")
    assert rows == [["DIV", "graph-meta-row", "Entities4", None],
                    ["DIV", "graph-meta-row", "Edges2", None],
                    ["DIV", "graph-meta-row graph-meta-focus", "Ego depth1", None],
                    ["A", "graph-meta-back", "← whole graph", "/graph"],
                    ["DIV", "graph-meta-row graph-meta-orphans", "without edges1", None]]
    page.locator(NODE).nth(2).dispatch_event("mouseenter")
    assert page.locator("#graph-tooltip .graph-tip-sub").text_content() == "node · lab"
    page.locator(NODE).nth(2).dispatch_event("click")
    expect(page.locator("#graph-panel-kind")).to_have_text("node")
    expect(page.locator("#graph-panel-meta")).to_have_text(
        "1 connection · 0 to other projects")


def test_empty_graph_and_load_error(open_page, demo_stack):
    page, _ = open_page()
    _route_graph(page, json={"nodes": [], "edges": [], "meta": {
        "total_entities": 0, "total_edges": 0, "orphan_count": 0, "dropped_edges": 0}})
    page.goto("/graph", wait_until="domcontentloaded")
    msg = page.locator("#graph-container > .graph-msg")
    expect(msg).to_have_text("No entities in the graph.")
    expect(msg).to_have_class("graph-msg graph-msg-center")
    assert page.evaluate("() => document.getElementById('graph-svg').childElementCount") == 0
    expect(page.locator("#graph-meta")).to_have_text("Entities0Edges0")
    expect(page.locator("#graph-stand-count")).to_have_text("0 nodes · 0 edges")

    page2, _ = open_page()
    _route_graph(page2, status=500, body="kaputt", content_type="text/plain")
    page2.goto("/graph", wait_until="domcontentloaded")
    msg2 = page2.locator("#graph-container > .graph-msg")
    expect(msg2).to_have_count(1)
    expect(msg2).to_have_class("graph-msg")
    assert msg2.text_content() == "The graph could not be loaded: HTTP 500"


def test_the_context_select_is_filled_once(open_page, demo_stack):
    page, _ = open_page()
    load(page)
    page.locator("[data-legend-toggle]").click()
    ctx = page.locator("#graph-context-filter")
    options = ctx.locator("option").all_text_contents()
    assert options[0] == "all" and "lab" in options
    seen = graph_requests(page)
    for value in ("lab", ""):
        seen.clear()
        with rerender(page):
            ctx.select_option(value)
        page.wait_for_timeout(300)
        assert len(seen) == 1 and "timeline=1" in seen[0], (value, seen)
        assert ctx.locator("option").all_text_contents() == options, value


def test_the_focus_pin_lets_go_after_settling(open_page, demo_stack):
    page, _ = open_page()
    _route_graph(page, json=_SYNTH)
    load(page, "/graph?focus=n-alpha&depth=1")
    w, h = page.evaluate("() => [document.getElementById('graph-container').clientWidth,"
                         " document.getElementById('graph-container').clientHeight]")
    centre = f"translate({w / 2:g},{h / 2:g})"
    settle(page)
    assert node_snapshot(page)[0]["transform"] == centre
    # a drag on another node re-heats the layout: the released focus moves too
    box = page.locator(NODE).nth(3).locator("circle.gn-c").bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 30, y + 20, steps=5)
    page.mouse.up()
    settle(page)
    assert node_snapshot(page)[0]["transform"] != centre
