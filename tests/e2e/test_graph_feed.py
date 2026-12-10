"""/graph sidebar "What has moved" and the fixed point in time (Graph v3,
Spec §5.6, a47). The a46 history column (all node events, a click or ←/→
travelling to an event's as_of) is gone: the sidebar lists the pulse feed
groups since the visit marker (/api/graph/moved), a click selects the node on
"now"; ←/→ step the time-travel slider (test_graph_time.py). A fixed point
in time (?as_of=, entity history, the date form) stays a server payload; the
a46 state guards that still apply stay: the as_of form keeps the ego focus,
"back to now", and the arrow keys stay put in the context select and under
the peek.
"""
from __future__ import annotations

from urllib.parse import quote

from playwright.sync_api import expect

from e2e_stack import page_problems
from graph_net import (graph_api, graph_requests, index_of, load, moved_api,
                       node_snapshot, rerender, select, slider, stand)


def _rows(page) -> list[list[str]]:
    return page.evaluate("""() => Array.from(document.querySelectorAll('#graph-feed-list .gm-row'))
      .map(r => [r.querySelector('.gm-row-title').textContent,
                 r.querySelector('.gm-row-meta').textContent,
                 r.querySelector('.gm-rel').textContent,
                 r.querySelector('.gm-ico').className])""")


def _expected(groups: list[dict]) -> list[list[str]]:
    return [[g["title"], f"{g['actor_label']} {g['verb']}"
             + (f" · ● {g['project_title']}" if g["project_title"] else ""),
             g["rel"], f"ev-ico gm-ico ev-{g['type_group']}"] for g in groups]


def _on_screen(page) -> tuple[set[str], set[str]]:
    """Ids of the nodes and the ends of the edges shown right now."""
    nodes = {g["id"] for g in node_snapshot(page) if g["display"] == ""}
    edges = set(map(tuple, page.evaluate("""() => {
      const v = window.ocellioGraph.state.view;
      return v.links.filter((e, i) => v.linkOn[i]).map(e => [e.source.id, e.target.id, e.relation]);
    }""")))
    return nodes, edges


def _load_moved(page, path: str = "/graph") -> tuple[dict, dict]:
    with moved_api(page) as info:
        data = load(page, path)
    moved = info.value.json()
    page.wait_for_function("() => document.querySelectorAll('#graph-feed-list .gm-row').length")
    return data, moved


def test_the_sidebar_lists_what_moved_since_the_marker(open_page, demo_stack):
    page, watch = open_page()
    _data, moved = _load_moved(page)
    assert moved["since"] and len(moved["groups"]) > 5
    assert _rows(page) == _expected(moved["groups"])
    expect(page.locator("#graph-feed-since")).to_have_text(moved["label"])
    assert moved["label"].startswith("Since your last visit ")
    # WP-4 F058: the legend under the list is translated
    assert page.locator(".gm-legend > span").all_text_contents() == [
        "new since you", "new edge", "size = edges", "Project ↔ project"]
    # truncated titles keep their full text as tooltip
    titles = page.locator("#graph-feed-list .gm-row-title")
    assert titles.first.get_attribute("title") == moved["groups"][0]["title"]
    # Review RC: the icon is a circle here (Spec §4.3; pulse.css' .ev-ico loads
    # later with radius 8), dot and project name never break apart
    ico = page.locator("#graph-feed-list .gm-ico").first
    assert ico.evaluate("e => getComputedStyle(e).borderRadius") == "50%"
    assert ico.bounding_box()["width"] == 26
    pj = page.locator("#graph-feed-list .gm-pj")
    assert pj.count() >= 1 and all(
        h <= 20 for h in pj.evaluate_all("els => els.map(e => e.getBoundingClientRect().height)"))
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_search_filters_and_the_empty_states(open_page, demo_stack):
    page, _ = open_page()
    _data, moved = _load_moved(page)
    word = moved["groups"][0]["title"].split()[0]
    search = page.locator("#graph-feed-search")
    search.fill(word.upper())
    want = [g for g in moved["groups"]
            if word.lower() in " ".join([g["title"], g["actor_label"], g["verb"],
                                         g["project_title"] or ""]).lower()]
    assert _rows(page) == _expected(want)
    search.fill("zzqx")
    expect(page.locator(".gm-empty p")).to_have_text("No events for “zzqx”.")
    page.locator(".gm-reset").click()
    assert search.input_value() == "" and _rows(page) == _expected(moved["groups"])
    # nothing moved at all: say so, no reset button
    page2, _ = open_page()
    page2.route(lambda url: "/api/graph/moved" in url,
                lambda route: route.fulfill(json={"since": "2026-09-26T12:30:00+00:00",
                                                  "label": "Since your last visit x",
                                                  "groups": [], "hidden_n": 0}))
    load(page2)
    expect(page2.locator(".gm-empty p")).to_have_text(
        "Nothing has moved since your last visit.")
    expect(page2.locator(".gm-reset")).to_have_count(0)


def test_a_row_selects_its_node_on_now(open_page, demo_stack):
    page, _ = open_page()
    data, moved = _load_moved(page)
    ids = {n["id"] for n in data["nodes"]}
    k, g = next((k, g) for k, g in enumerate(moved["groups"])
                if g["node_id"] in ids and g["type_group"] == "created")
    page.locator("#graph-slider").fill("4")
    assert slider(page) == 4
    seen = graph_requests(page)
    page.locator("#graph-feed-list .gm-row").nth(k).click()
    title = data["nodes"][index_of(data, g["node_id"])]["title"]
    expect(page.locator("#graph-panel-title")).to_have_text(title)
    assert slider(page) == 13 and stand(page) == "now"
    assert seen == []                        # on screen already: no reload
    # a push row selects its project
    p = next((k, g) for k, g in enumerate(moved["groups"]) if g["type_group"] == "pushed")
    page.locator("#graph-panel-close").click()
    page.locator("#graph-feed-list .gm-row").nth(p[0]).click()
    expect(page.locator("#graph-panel-title")).to_have_text(p[1]["project_title"])


def test_a_row_outside_the_view_reroots_on_its_node(open_page, demo_stack):
    hub = demo_stack.summary.showcase_entity_id
    page, _ = open_page()
    ego, moved = _load_moved(page, f"/graph?focus={hub}&depth=1")
    ids = {n["id"] for n in ego["nodes"]}
    k, g = next((k, g) for k, g in enumerate(moved["groups"])
                if g["node_id"] and g["node_id"] not in ids and g["type_group"] != "pushed")
    with graph_api(page, lambda url: f"focus={g['node_id']}" in url) as info, rerender(page):
        page.locator("#graph-feed-list .gm-row").nth(k).click()
    assert page.url.endswith(f"/graph?focus={g['node_id']}&depth=1")
    node = next(n for n in info.value.json()["nodes"] if n["id"] == g["node_id"])
    expect(page.locator("#graph-panel-title")).to_have_text(node["title"])


def test_as_of_form_keeps_the_ego_focus_and_is_prefilled(open_page, demo_stack):
    hub = demo_stack.summary.showcase_entity_id
    page, _ = open_page()
    load(page, f"/graph?focus={hub}&depth=1")
    page.locator("[data-legend-toggle]").click()
    page.locator("#graph-legend-body input[name='as_of']").fill("2026-09-22")
    with graph_api(page, lambda url: f"focus={hub}&depth=1&as_of=2026-09-22" in url) as info, \
            rerender(page):
        page.locator(".asof-form button[type='submit']").click()
    assert page.url.endswith(f"/graph?focus={hub}&depth=1&as_of=2026-09-22")
    meta = info.value.json()["meta"]
    # review a47: a date is the end of its Berlin day (ADR N7), not UTC midnight
    assert stand(page) == meta["as_of_label"] == "22 Sep 23:59"
    expect(page.locator("#graph-stand-hint")).to_have_text(
        "As of: 22 Sep 23:59 (fixed date) — edges as they were, nodes as they are today")
    # the slider shows the day of the fixed point — and that stage shows the
    # same graph (one step on and back: client-side, no fixed point)
    labels = [s["label"] for s in meta["timeline"]["stages"]]
    k = labels.index("22 Sep")
    assert slider(page) == k
    fixed = _on_screen(page)
    back = page.locator("#graph-meta a.graph-meta-back").first
    expect(back).to_have_attribute("href", f"/graph?focus={hub}&depth=1")
    with graph_api(page, lambda url: "as_of=" not in url), rerender(page):
        page.keyboard.press("ArrowRight")
    page.keyboard.press("ArrowLeft")
    assert slider(page) == k and stand(page) == "22 Sep"
    assert _on_screen(page) == fixed
    # a URL with a timestamp prefills the date field
    load(page, "/graph?as_of=" + quote("2026-09-20T10:00:00+00:00", safe=""))
    assert page.locator("#graph-legend-body input[name='as_of']").input_value() == "2026-09-20"
    assert stand(page) == "20 Sep 12:00"


def test_back_to_now_and_moving_the_slider_leave_the_fixed_point(open_page, demo_stack):
    page, watch = open_page()
    load(page, "/graph?as_of=2026-09-24")
    page.locator("[data-legend-toggle]").click()
    with graph_api(page, lambda url: "as_of=" not in url), rerender(page):
        page.locator("#graph-meta a.graph-meta-back", has_text="← back to now").click()
    assert page.url.endswith("/graph") and stand(page) == "now" and slider(page) == 13
    # browser back returns to the fixed point
    with graph_api(page, lambda url: "as_of=2026-09-24" in url), rerender(page):
        page.go_back()
    assert stand(page) == "24 Sep 23:59"
    # moving the slider leaves it for the client-side stages
    with graph_api(page, lambda url: "as_of=" not in url and "timeline=1" in url), rerender(page):
        page.locator("#graph-slider").fill("10")
    assert page.url.endswith("/graph") and slider(page) == 10
    assert stand(page) != "now" and "fixed date" not in \
        page.locator("#graph-stand-hint").text_content()
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_arrow_keys_stay_put_in_the_select_and_under_the_peek(open_page, demo_stack):
    hub = demo_stack.summary.showcase_entity_id
    page, _ = open_page()
    data = load(page)
    seen = graph_requests(page)
    page.locator("[data-legend-toggle]").click()
    ctx = page.locator("#graph-context-filter")
    ctx.focus()
    # a synthetic keydown reaches the page handler without the select's own
    # default action (a real ArrowLeft may change the option on Linux)
    ctx.dispatch_event("keydown", {"key": "ArrowLeft"})
    page.wait_for_timeout(200)
    assert slider(page) == 13
    # the peek slide-over sits above the graph; the focus stays on the link
    select(page, index_of(data, hub))
    with page.expect_response(lambda r: "partial=1" in r.url):
        page.locator("#graph-panel-open").click(modifiers=["Shift"])
    expect(page.locator("#peek")).to_be_visible()
    page.keyboard.press("ArrowLeft")
    page.wait_for_timeout(200)
    assert slider(page) == 13
    # with the peek closed the same key steps the slider
    page.locator("#peek-close").click()
    page.keyboard.press("ArrowLeft")
    assert slider(page) == 12
    assert seen == []                        # a stage is a client-side filter
