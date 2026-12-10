"""Graph v3 frame (Spec §4.1/§5.6, ADR G5, a47): the Graph tab only in the
desktop top nav, the page at 100dvh without scrolling (WP-3 F024), the
layers with their localStorage state, hulls as links to the project page,
labels that step back when zoomed out (text keeps its screen size), and a
dragged node that follows the pointer (a46 finding: d3.drag dragged a
throw-away subject).
"""
from __future__ import annotations

import json

from playwright.sync_api import expect

from e2e_stack import page_problems
from graph_net import (NODE, classes, edge_snapshot, load, node_snapshot, settle,
                       translate_of)


def test_the_graph_tab_is_desktop_only(open_page, demo_stack):
    page, watch = open_page()
    load(page)
    tab = page.locator(".topnav-tabs a[href='/graph']")
    expect(tab).to_be_visible()
    expect(tab).to_have_class("nav-tab is-active")
    expect(tab).to_have_text("⤳Graph")
    expect(page.locator(".topnav-tabs a.is-active")).to_have_count(1)
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []
    phone, watch2 = open_page(width=390)
    phone.goto("/pulse", wait_until="domcontentloaded")
    expect(phone.locator(".bottomnav")).to_be_visible()
    assert phone.locator(".bottomnav a").evaluate_all(
        "as => as.map(a => a.getAttribute('href'))") == ["/pulse", "/entities", "/projects"]
    expect(phone.locator(".bottomnav .bn-konto")).to_be_visible()
    expect(phone.locator("a[href='/graph']:visible")).to_have_count(0)
    assert page_problems(phone, watch2, demo_stack.summary, width=390) == []


def test_the_page_fills_the_viewport_without_scrolling(open_page, demo_stack):
    page, _ = open_page()
    load(page)
    box = page.evaluate("""() => { const l = document.querySelector('.graph-layout')
      .getBoundingClientRect(); return [l.top, l.bottom, window.innerHeight,
      document.documentElement.scrollHeight, getComputedStyle(document.body).height]; }""")
    top, bottom, inner, scroll, body = box
    assert top == 56 and bottom == inner == scroll    # calc(100dvh - 56px)
    assert body == f"{inner}px"


def test_layers_toggle_and_are_remembered(open_page, demo_stack):
    page, _ = open_page()
    data = load(page)
    pill = {k: page.locator(f".layer-pill[data-layer='{k}']")
            for k in ("hulls", "cross", "quiet", "labels")}
    for p in pill.values():
        expect(p).to_have_attribute("aria-pressed", "true")
    quiet = {n["id"] for n in data["nodes"] if n["quiet"] and n["kind"] != "project"}
    assert quiet
    pill["quiet"].click()
    pill["cross"].click()
    pill["hulls"].click()
    pill["labels"].click()
    for n, g in zip(data["nodes"], node_snapshot(page)):
        assert g["display"] == ("none" if n["id"] in quiet else "")
        assert g["labelShown"] is False
    for e, line in zip(data["edges"], edge_snapshot(page)):
        if e["cross"] or e["source"] in quiet or e["target"] in quiet:
            assert line["display"] == "none"
    expect(page.locator("#graph-svg .g-hulls")).to_be_hidden()
    stored = json.loads(page.evaluate("() => localStorage.getItem('ocellio-graph-layers')"))
    assert stored == {"hulls": False, "cross": False, "quiet": False, "labels": False}
    # a reload keeps them off
    load(page)
    for p in pill.values():
        expect(p).to_have_attribute("aria-pressed", "false")
    assert all(g["display"] == "none" for n, g in zip(data["nodes"], node_snapshot(page))
               if n["id"] in quiet)
    pill["cross"].click()
    for e, line in zip(data["edges"], edge_snapshot(page)):
        if e["cross"] and not e["valid_to"] and e["source"] not in quiet \
                and e["target"] not in quiet:
            assert line["display"] == ""


def test_a_hull_opens_its_project(open_page, demo_stack):
    pid = demo_stack.summary.showcase_project_id
    page, _ = open_page()
    load(page)
    hull = page.locator(f"#graph-svg a.g-hull[data-project='{pid}']")
    expect(hull).to_have_attribute("href", f"/projects/{pid}")
    # the caption above the nodes links there too (review a47)
    page.locator(f"#graph-svg a.g-hull-label[data-project='{pid}'] .g-hull-t").dispatch_event("click")
    page.wait_for_url(f"**/projects/{pid}")
    load(page)
    page.locator(f"#graph-svg a.g-hull[data-project='{pid}'] .g-hull-c").dispatch_event("click")
    page.wait_for_url(f"**/projects/{pid}")


def _zoom(page, k: float) -> None:
    page.evaluate("""k => { const v = window.ocellioGraph.state.view;
      d3.select(v.svgEl).call(v.zoom.transform, d3.zoomIdentity.scale(k)); }""", k)


def _shown_labels(page) -> list[tuple[str, list[float]]]:
    return page.evaluate("""() => Array.from(document.querySelectorAll('#graph-svg text.gn-l'))
      .filter(l => getComputedStyle(l).display !== 'none')
      .map(l => { const r = l.getBoundingClientRect();
                  return [l.getAttribute('data-for'), [r.left, r.top, r.right, r.bottom]]; })""")


def _no_overlap(boxes) -> bool:
    return not any(a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]
                   for i, a in enumerate(boxes) for b in boxes[i + 1:])


def test_zoomed_out_labels_step_back(open_page, demo_stack):
    """Review a47: which labels show is graph-labels.js's call — far out only
    new nodes (at most 16), halfway only new nodes, from zoom 0.85 all; each
    of them only where it overlaps no other label (declutter)."""
    page, _ = open_page()
    data = load(page)
    new = {n["id"] for n in data["nodes"] if n["is_new"]}
    k = page.evaluate("() => d3.zoomTransform(document.getElementById('graph-svg')).k")
    assert k < 0.5                            # the whole demo graph fits only far out
    # far out the hull captions carry the overview, the new nodes say what
    shown = _shown_labels(page)
    assert 0 < len(shown) <= 16 and {i for i, _b in shown} <= new
    assert _no_overlap([b for _i, b in shown])
    size = page.locator("#graph-svg .g-hull-t").first.evaluate(
        "t => t.getBoundingClientRect().height")
    assert 11 <= size <= 20                   # ~13px on screen, not k × 13px
    # … halfway only new nodes keep theirs, at 10.5px on screen …
    _zoom(page, 0.7)
    shown = _shown_labels(page)
    assert shown and {i for i, _b in shown} <= new and _no_overlap([b for _i, b in shown])
    size = page.locator("#graph-svg text.gn-l:not(.lbl-off)").first.evaluate(
        "t => t.getBoundingClientRect().height")
    assert 10 <= size <= 16
    # … and zoomed in the others come back, still without overlap
    _zoom(page, 1)
    shown = _shown_labels(page)
    assert {i for i, _b in shown} - new and _no_overlap([b for _i, b in shown])


def test_a_dragged_node_follows_the_pointer(open_page, demo_stack):
    page, _ = open_page()
    load(page)
    settle(page)
    i = next(k for k, g in enumerate(node_snapshot(page)) if "is-project" in classes(g))
    circle = page.locator(NODE).nth(i).locator("circle.gn-c")
    box = circle.bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 120, y + 60, steps=8)
    page.wait_for_timeout(250)               # the simulation ticks the pinned node there
    after = circle.bounding_box()
    page.mouse.up()
    cx, cy = after["x"] + after["width"] / 2, after["y"] + after["height"] / 2
    assert abs(cx - (x + 120)) < 3 and abs(cy - (y + 60)) < 3
    tx, _ty = translate_of(node_snapshot(page)[i]["transform"])
    assert tx
