"""Graph v3 review a47, two small ones:

- a row of "What has moved" whose node hides behind the layer "Quiet
  nodes" switches the layer on (and keeps it), instead of opening the panel
  for a node that stays invisible;
- Enter on a focused hull link (an SVG <a>, tagName "a") follows the link to
  the project even with a node selected — before, the page handler opened
  the selected entity instead.
"""
from __future__ import annotations

import json

from playwright.sync_api import expect

from graph_net import index_of, load, node_snapshot, select


def test_a_row_of_a_quiet_node_switches_the_layer_on(open_page, demo_stack):
    page, _ = open_page()
    data = load(page)
    q = next(n for n in data["nodes"] if n["quiet"] and n["kind"] != "project")

    def point_at_quiet(route):
        moved = route.fetch().json()
        moved["groups"][0].update({"node_id": q["id"], "node_ids": [q["id"]]})
        route.fulfill(json=moved)

    page.route(lambda url: "/api/graph/moved" in url, point_at_quiet)
    load(page)
    page.wait_for_function("() => document.querySelectorAll('#graph-feed-list .gm-row').length")
    page.locator(".layer-pill[data-layer='quiet']").click()
    i = index_of(data, q["id"])
    assert node_snapshot(page)[i]["display"] == "none"
    page.locator("#graph-feed-list .gm-row").first.click()
    expect(page.locator("#graph-panel-title")).to_have_text(q["title"])
    assert node_snapshot(page)[i]["display"] == ""
    expect(page.locator(".layer-pill[data-layer='quiet']")).to_have_attribute("aria-pressed", "true")
    stored = json.loads(page.evaluate("() => localStorage.getItem('ocellio-graph-layers')"))
    assert stored["quiet"] is True


def test_enter_on_a_hull_link_opens_the_project(open_page, demo_stack):
    hub = demo_stack.summary.showcase_entity_id
    pid = demo_stack.summary.showcase_project_id
    page, _ = open_page()
    data = load(page)
    select(page, index_of(data, hub))
    expect(page.locator("#graph-panel")).to_be_visible()
    page.locator(f"#graph-svg a.g-hull[data-project='{pid}']").focus()
    page.keyboard.press("Enter")
    page.wait_for_url(f"**/projects/{pid}")
