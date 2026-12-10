"""/graph selection mode: the sidebar panel, neighbours at full strength and
the rest stepping back, the node's edges with their relation as pills, the
breadcrumb trail, the camera following a selection, shift-click re-focus,
"Neighborhood only", the way back to the full graph, and the ways out to the
entity page. Written for a46, moved to Graph v3 (Spec §5.6) with a47.
"""
from __future__ import annotations

from playwright.sync_api import expect

from e2e_stack import page_problems
from graph_net import (NODE, chip_text, classes, edge_snapshot, graph_api, index_of, load,
                       neighbours, node_snapshot, panel_rows, rerender, root_transform,
                       scale_of, select, settle, trail, translate_of)


def _assert_selection(page, data: dict, node_id: str) -> None:
    keep = {node_id} | {p for p, _r, _d in neighbours(data, node_id)}
    for n, g in zip(data["nodes"], node_snapshot(page)):
        c = classes(g)
        assert ("is-dim" in c) is (n["id"] not in keep), n["title"]
        assert ("is-sel" in c) is (n["id"] == node_id)
        assert float(g["opacity"]) == (1.0 if n["id"] in keep else 0.18)
    hot = 0
    for e, line in zip(data["edges"], edge_snapshot(page)):
        c = set(line["cls"].split())
        mine = node_id in (e["source"], e["target"]) and not e["valid_to"]
        assert ("is-hot" in c) is mine and ("is-dim" in c) is (not mine)
        hot += mine
    pills = page.locator("#graph-svg .g-pill .g-pill-t").all_text_contents()
    assert sorted(pills) == sorted(r for _p, r, _d in neighbours(data, node_id))
    assert len(pills) == hot
    # hulls without a member among the selection step back
    member_of = {n["id"]: n["project_id"] for n in data["nodes"]}
    related = {member_of[i] for i in keep if member_of.get(i)}
    for pid, cls in page.evaluate("""() => Array.from(document.querySelectorAll('a.g-hull'))
        .map(a => [a.getAttribute('data-project'), a.getAttribute('class')])"""):
        assert ("is-dim" in cls.split()) is (pid not in related), pid


def _assert_cleared(page) -> None:
    for g in node_snapshot(page):
        assert not classes(g) & {"is-dim", "is-sel"}
    for line in edge_snapshot(page):
        assert not set(line["cls"].split()) & {"is-dim", "is-hot"}
    expect(page.locator("#graph-svg .g-pill")).to_have_count(0)
    expect(page.locator("#graph-feed")).to_be_visible()


def test_click_fills_the_panel_and_dims_the_rest(open_page, demo_stack):
    hub = demo_stack.summary.showcase_entity_id
    page, watch = open_page()
    data = load(page)
    i = index_of(data, hub)
    n = data["nodes"][i]
    select(page, i)
    expect(page.locator("#graph-panel")).to_be_visible()
    expect(page.locator("#graph-feed")).to_be_hidden()
    expect(page.locator("#graph-panel-title")).to_have_text(n["title"])
    expect(page.locator("#graph-panel-kind")).to_have_text(n["kind"])
    rows = neighbours(data, hub)
    by_id = {m["id"]: m for m in data["nodes"]}
    cross = sum(1 for e in data["edges"] if hub in (e["source"], e["target"])
                and not e["valid_to"] and e["cross"])
    when = "new since you" if n["is_new"] else f"created {n['created_label']}"
    expect(page.locator("#graph-panel-meta")).to_have_text(
        f"{len(rows)} connection{'' if len(rows) == 1 else 's'} · {cross} to other projects · {when}")
    expect(page.locator("#graph-panel-open")).to_have_attribute("href", f"/entities/{hub}")
    expect(page.locator("#graph-panel-project")).to_contain_text(
        next(p["title"] for p in data["meta"]["projects"] if p["id"] == n["project_id"]))
    assert len(rows) > 2 and cross >= 1
    want = sorted(rows, key=lambda r: (r[1], r[2]))
    assert panel_rows(page) == [(("→ " if d == "out" else "← ") + r, by_id[p]["title"])
                                for p, r, d in want]
    crossed = page.locator("#graph-panel-neighbors .gp-cross").all_text_contents()
    assert len(crossed) == cross and all(t.startswith("⇄ ") for t in crossed)
    _assert_selection(page, data, hub)
    assert trail(page) == []                 # one selection: no trail yet
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_switching_and_closing_the_selection(open_page, demo_stack):
    hub = demo_stack.summary.showcase_entity_id
    page, _ = open_page()
    data = load(page)
    i = index_of(data, hub)
    near = {p for p, _r, _d in neighbours(data, hub)}
    j = next(k for k, n in enumerate(data["nodes"])
             if n["id"] not in near and n["id"] != hub and not n["quiet"]
             and neighbours(data, n["id"]))
    select(page, i)
    select(page, j)                          # A → B directly
    _assert_selection(page, data, data["nodes"][j]["id"])
    assert [t for t, _c in trail(page)] == [chip_text(data["nodes"][i]["title"]),
                                           chip_text(data["nodes"][j]["title"])]
    select(page, j)                          # the selected node again closes
    expect(page.locator("#graph-panel")).to_be_hidden()
    _assert_cleared(page)
    select(page, i)
    page.keyboard.press("Escape")
    expect(page.locator("#graph-panel")).to_be_hidden()
    _assert_cleared(page)
    select(page, i)
    page.locator("#graph-panel-close").click()
    expect(page.locator("#graph-panel")).to_be_hidden()
    _assert_cleared(page)
    # a filter that hides the selected node lifts the selection
    select(page, i)
    page.locator("[data-legend-toggle]").click()
    page.locator(f"[data-kind-filter='{data['nodes'][i]['kind']}']").uncheck()
    expect(page.locator("#graph-panel")).to_be_hidden()


def test_escape_with_an_overlay_open_keeps_the_selection(open_page, demo_stack):
    """a46 finding: cmdk.js/peek.js closed their overlay first and the graph
    saw it closed — one Esc lifted overlay and selection at once."""
    hub = demo_stack.summary.showcase_entity_id
    page, _ = open_page()
    data = load(page)
    select(page, index_of(data, hub))
    page.locator("#cmdk-trigger").click()
    expect(page.locator("#cmdk")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#cmdk")).to_be_hidden()
    expect(page.locator("#graph-panel")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#graph-panel")).to_be_hidden()


def test_neighbour_rows_and_the_trail(open_page, demo_stack):
    hub = demo_stack.summary.showcase_entity_id
    page, _ = open_page()
    data = load(page)
    titles = {m["id"]: m["title"] for m in data["nodes"]}
    select(page, index_of(data, hub))
    first_peer = sorted(neighbours(data, hub), key=lambda r: (r[1], r[2]))[0][0]
    page.locator("#graph-panel-neighbors .gp-row").first.click()
    expect(page.locator("#graph-panel-title")).to_have_text(titles[first_peer])
    _assert_selection(page, data, first_peer)
    assert trail(page) == [(chip_text(titles[hub]), None),
                           (chip_text(titles[first_peer]), "true")]
    assert page.locator("#graph-panel-trail .graph-trail-sep").all_text_contents() == ["›"]
    # jumping back truncates the forward history
    page.locator("#graph-panel-trail .graph-trail-chip").first.click()
    expect(page.locator("#graph-panel-title")).to_have_text(titles[hub])
    assert trail(page) == []
    # the trail keeps the last eight selections
    picked = [k for k, n in enumerate(data["nodes"]) if n["id"] != hub][:10]
    for k in picked:
        select(page, k)
    assert [t for t, _c in trail(page)] == [chip_text(data["nodes"][k]["title"])
                                           for k in picked[-8:]]


def test_selection_frames_the_node_with_its_near_neighbours(open_page, demo_stack):
    """Review a47: the camera frames the selection and its neighbours within
    240 layout units at zoom 0.9 … 1.4 (labels and pills need the room); the
    frame's centre lands in the middle of the canvas."""
    hub = demo_stack.summary.showcase_entity_id
    page, _ = open_page()
    data = load(page)
    settle(page)
    w, h = page.evaluate("() => [document.getElementById('graph-container').clientWidth,"
                         " document.getElementById('graph-container').clientHeight]")
    i = index_of(data, hub)
    select(page, i)
    page.wait_for_timeout(700)               # d3 transition: 400 ms
    root = root_transform(page)
    k, (tx, ty) = scale_of(root), translate_of(root)
    assert 0.9 <= k <= 1.4
    pos = {g["id"]: translate_of(g["transform"]) for g in node_snapshot(page)}
    x, y = pos[hub]
    frame = [pos[hub]] + [pos[p] for p, _r, _d in neighbours(data, hub)
                          if ((pos[p][0] - x) ** 2 + (pos[p][1] - y) ** 2) ** 0.5 <= 240]
    cx = (min(p[0] for p in frame) + max(p[0] for p in frame)) / 2
    cy = (min(p[1] for p in frame) + max(p[1] for p in frame)) / 2
    assert abs(tx + k * cx - w / 2) < 1 and abs(ty + k * cy - h / 2) < 1
    assert 0 <= tx + k * x <= w and 0 <= ty + k * y <= h


def test_shift_click_nur_nachbarschaft_and_back_to_the_full_graph(open_page, demo_stack):
    hub = demo_stack.summary.showcase_entity_id
    page, watch = open_page()
    data = load(page)
    with graph_api(page, lambda url: f"focus={hub}&depth=2" in url) as info, rerender(page):
        select(page, index_of(data, hub), shiftKey=True)
    assert page.url.endswith(f"/graph?focus={hub}&depth=2")
    ego = info.value.json()
    expect(page.locator("#graph-panel")).to_be_hidden()
    expect(page.locator(".graph-meta-focus .graph-meta-value")).to_have_text("2")
    assert node_snapshot(page)[index_of(ego, hub)]["halo"] is True
    # "← whole graph" returns without a page load (pushState)
    page.locator("[data-legend-toggle]").click()
    with graph_api(page, lambda url: "focus=" not in url), rerender(page):
        page.locator("#graph-meta a.graph-meta-back").click()
    assert page.url.endswith("/graph")
    expect(page.locator(".graph-meta-focus")).to_have_count(0)
    # browser back restores the ego view from the URL (popstate)
    with graph_api(page, lambda url: f"focus={hub}" in url), rerender(page):
        page.go_back()
    assert page.url.endswith(f"/graph?focus={hub}&depth=2")
    # "Neighborhood only ✓" on the focus toggles back to the full graph and
    # keeps the selection
    ego = load(page, page.url)
    select(page, index_of(ego, hub))
    expect(page.locator("#graph-panel-focus")).to_have_text("Neighborhood only ✓")
    expect(page.locator("#graph-panel-focus")).to_have_attribute("aria-pressed", "true")
    with graph_api(page, lambda url: "focus=" not in url), rerender(page):
        page.locator("#graph-panel-focus").click()
    expect(page.locator("#graph-panel-title")).to_have_text(ego["nodes"][index_of(ego, hub)]["title"])
    expect(page.locator("#graph-panel-focus")).to_have_text("Neighborhood only")
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_double_click_and_enter_open_the_entity(open_page, demo_stack):
    hub = demo_stack.summary.showcase_entity_id
    page, _ = open_page()
    data = load(page)
    page.locator(NODE).nth(index_of(data, hub)).dispatch_event("dblclick")
    page.wait_for_url(f"**/entities/{hub}")
    data = load(page)
    select(page, index_of(data, hub))
    page.keyboard.press("Enter")
    page.wait_for_url(f"**/entities/{hub}")
    # a project node opens its project page
    data = load(page)
    pid = demo_stack.summary.showcase_project_id
    page.locator(NODE).nth(index_of(data, pid)).dispatch_event("dblclick")
    page.wait_for_url(f"**/projects/{pid}")
