"""Smoke: /graph against the seeded stack — load, select a node, switch the
context, ego depth, a fixed point in time (as_of). Precondition for the
graph.js refactor and Puls v3 PR-6 (a47, Graph v3: node selector g.gn)."""
from __future__ import annotations

from datetime import timedelta

from playwright.sync_api import expect

from e2e_stack import page_problems

NODE = "#graph-svg g.gn"


def _load(page, path: str = "/graph") -> None:
    with page.expect_response(lambda r: "/api/graph?" in r.url or r.url.endswith("/api/graph")):
        page.goto(path, wait_until="domcontentloaded")
    page.wait_for_selector(f"{NODE} >> nth=0", state="attached")


def _api(page, predicate):
    return page.expect_response(lambda r: "/api/graph" in r.url and "/events" not in r.url and "/moved" not in r.url
                                and predicate(r.url))


def test_graph_loads_and_selects_a_node(open_page, demo_stack):
    page, watch = open_page()
    _load(page)
    assert page.locator(NODE).count() > 50
    page.locator(NODE).first.dispatch_event("click")
    panel = page.locator("#graph-panel")
    expect(panel).to_be_visible()
    expect(page.locator("#graph-panel-title")).not_to_have_text("")
    expect(page.locator("#graph-panel-meta")).to_contain_text("connection")
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_graph_context_switch_reloads_only_that_context(open_page, demo_stack):
    page, watch = open_page()
    _load(page)
    page.locator("[data-legend-toggle]").click()
    options = page.locator("#graph-context-filter option").all_text_contents()
    assert {"dev", "lab", "clients"} <= set(options)
    with _api(page, lambda url: "context=lab" in url) as info:
        page.select_option("#graph-context-filter", "lab")
    nodes = info.value.json()["nodes"]
    assert nodes and {n["context"] for n in nodes} == {"lab"}
    expect(page.locator(NODE)).to_have_count(len(nodes))
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_graph_ego_depth(open_page, demo_stack):
    hub = demo_stack.summary.showcase_entity_id
    page, watch = open_page()
    counts = {}
    for depth in (1, 3):
        with _api(page, lambda url, d=depth: f"depth={d}" in url) as info:
            page.goto(f"/graph?focus={hub}&depth={depth}", wait_until="domcontentloaded")
        payload = info.value.json()
        assert payload["meta"]["focus"] == hub and payload["meta"]["depth"] == depth
        assert hub in {n["id"] for n in payload["nodes"]}
        expect(page.locator(".graph-meta-focus .graph-meta-value")).to_have_text(str(depth))
        counts[depth] = len(payload["nodes"])
    assert 1 < counts[1] < counts[3]
    # "Neighborhood only" re-roots the ego graph on the selected node (DOM
    # order = payload order).
    other = next(i for i, n in enumerate(payload["nodes"]) if n["id"] != hub)
    page.locator(NODE).nth(other).dispatch_event("click")
    with _api(page, lambda url: "focus=" in url and hub not in url):
        page.locator("#graph-panel-focus").click()
    assert "focus=" in page.url and "depth=3" in page.url
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_graph_as_of_time_travel(open_page, demo_stack):
    page, watch = open_page()
    _load(page)
    now_edges = page.evaluate("() => fetch('/api/graph').then(r => r.json())")["meta"]
    day = (demo_stack.summary.now - timedelta(days=10)).date().isoformat()
    page.locator("[data-legend-toggle]").click()
    page.locator("#graph-legend-body input[name='as_of']").fill(day)
    with _api(page, lambda url: f"as_of={day}" in url) as info:
        page.locator(".asof-form button[type='submit']").click()
    past = info.value.json()["meta"]
    assert past["as_of"].startswith(day)
    assert past["total_edges"] < now_edges["total_edges"]
    expect(page.locator("#graph-stand-value")).to_have_text(past["as_of_label"])
    assert f"as_of={day}" in page.url
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_graph_at_390px(open_page, demo_stack):
    page, watch = open_page(width=390)
    _load(page)
    assert page_problems(page, watch, demo_stack.summary, width=390) == []
