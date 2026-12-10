"""Graph v3 review a47, replacing the a46 guards for events whose node is
gone: a row of "What moved" without click target (its node is
archived, /api/graph/moved node_id None) is plain text — no reload, no empty
canvas —, and an ego view that finds nothing names its filters and leads back
to the whole graph (a41 lesson: empty states offer a reset)."""
from __future__ import annotations

from playwright.sync_api import expect

from e2e_stack import page_problems
from graph_net import NODE, graph_api, graph_requests, load, rerender


def test_a_row_without_a_node_is_plain_text(open_page, demo_stack):
    page, watch = open_page()

    def gone_first(route):
        data = route.fetch().json()
        data["groups"][0].update({"type_group": "archived", "node_id": None, "node_ids": []})
        route.fulfill(json=data)

    page.route(lambda url: "/api/graph/moved" in url, gone_first)
    load(page)
    rows = page.locator("#graph-feed-list .gm-row")
    assert "is-static" in rows.first.get_attribute("class").split()
    assert rows.first.evaluate("r => r.tagName") == "DIV"
    assert rows.nth(1).evaluate("r => r.tagName") == "BUTTON"
    seen = graph_requests(page)
    rows.first.click()
    page.wait_for_timeout(300)
    assert seen == [] and page.url.endswith("/graph")
    expect(page.locator("#graph-panel")).to_be_hidden()
    assert rows.first.evaluate("r => getComputedStyle(r).cursor") == "default"
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_an_empty_ego_view_names_the_filter_and_leads_back(open_page, demo_stack):
    page, watch = open_page()
    gone = "01a00000-0000-7000-8000-000000000000"      # no such node
    data = load(page, f"/graph?focus={gone}&depth=1")
    assert data["nodes"] == []
    msg = page.locator("#graph-container > .graph-empty")
    expect(msg.locator("p")).to_have_text(
        "No entities in this view (neighborhood of a node).")
    reset = msg.locator("button.graph-empty-reset")
    expect(reset).to_have_text("← whole graph")
    box = reset.bounding_box()
    assert box["height"] >= 44
    with graph_api(page, lambda url: "focus=" not in url) as info, rerender(page):
        reset.click()
    assert page.url.endswith("/graph")
    full = info.value.json()
    page.wait_for_function("n => document.querySelectorAll(%r).length === n" % NODE,
                           arg=len(full["nodes"]))
    expect(page.locator("#graph-container > .graph-msg")).to_have_count(0)
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []
