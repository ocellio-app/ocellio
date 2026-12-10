"""Graph v3 time travel (Spec §5.6, ADR G1, a47): 14 day stages from
meta.timeline, applied on the client over created_at / valid_from /
valid_to — no request per stage. Play runs by click only, never on load;
dragging stops it; ◀ ▶ step the slider; with prefers-reduced-motion Play
jumps to "now" and no pulse, glow or moving dash runs.
"""
from __future__ import annotations

from datetime import datetime

from playwright.sync_api import expect

from e2e_stack import page_problems
from graph_net import (classes, edge_snapshot, edges_label, graph_requests, load,
                       node_snapshot, nodes_label, slider, stand)


def _t(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


def _shown_at(data: dict, k: int) -> tuple[set[str], set[str]]:
    """Node and edge ids a stage shows (Spec §5.6, graph_timeline)."""
    stages = data["meta"]["timeline"]["stages"]
    if k == 13:
        nodes = {n["id"] for n in data["nodes"]}
        edges = {e["id"] for e in data["edges"] if not e["valid_to"]}
        return nodes, edges
    at = _t(stages[k]["at"])
    nodes = {n["id"] for n in data["nodes"] if _t(n["created_at"]) < at}
    edges = {e["id"] for e in data["edges"]
             if _t(e["valid_from"]) < at and (not e["valid_to"] or _t(e["valid_to"]) >= at)
             and e["source"] in nodes and e["target"] in nodes}
    return nodes, edges


def _on_screen(page, data: dict) -> tuple[set[str], set[str]]:
    nodes = {g["id"] for g in node_snapshot(page) if g["display"] == ""}
    edges = {e["id"] for e, line in zip(data["edges"], edge_snapshot(page))
             if line["display"] == ""}
    return nodes, edges


def test_nothing_plays_on_load(open_page, demo_stack):
    page, watch = open_page(reduced_motion="no-preference")
    data = load(page)
    page.wait_for_timeout(2000)              # longer than two Play steps (650 ms)
    assert slider(page) == 13 and stand(page) == "now"
    play = page.locator("#graph-play")
    expect(play).to_have_attribute("aria-pressed", "false")
    expect(play).to_have_text("▶")
    assert page.evaluate("() => window.ocellioGraph.state.playTimer") is None
    t = data["meta"]["timeline"]
    expect(page.locator("#graph-slider-first")).to_have_text(t["first_label"])
    expect(page.locator("#graph-slider-last")).to_have_text("today")
    marker = page.locator("#graph-marker")
    expect(marker).to_be_visible()
    expect(marker).to_have_text("last here ▼")
    assert f"pos-{t['marker_pos']}" in marker.get_attribute("class").split()
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_the_slider_shows_each_stage_without_a_request(open_page, demo_stack):
    page, watch = open_page()
    data = load(page)
    stages = data["meta"]["timeline"]["stages"]
    seen = graph_requests(page)
    for k in (0, 6, 12, 13):
        page.locator("#graph-slider").fill(str(k))
        assert _on_screen(page, data) == _shown_at(data, k), k
        want = "now" if k == 13 else stages[k]["label"]
        assert stand(page) == want
        nodes, edges = _shown_at(data, k)
        count = f"{nodes_label(len(nodes))} · {edges_label(len(edges))}"
        expect(page.locator("#graph-stand-count")).to_have_text(count)
        hint = ("As of: now" if k == 13
                else f"As of: {want} — edges as they were, nodes as they are today")
        expect(page.locator("#graph-stand-hint")).to_have_text(hint)
        assert page.locator("#graph-slider").get_attribute("aria-valuetext") == want
        past = "is-past" in page.locator("#graph-stand").get_attribute("class").split()
        assert past is (k != 13)
    assert seen == []
    # the stages differ: ended edges show in the past, new nodes only lately
    assert _shown_at(data, 0)[1] - _shown_at(data, 13)[1]
    assert len(_shown_at(data, 0)[0]) < len(_shown_at(data, 13)[0])
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_arrow_keys_step_the_slider(open_page, demo_stack):
    page, _ = open_page()
    data = load(page)
    page.keyboard.press("ArrowLeft")
    page.keyboard.press("ArrowLeft")
    assert slider(page) == 11 and _on_screen(page, data) == _shown_at(data, 11)
    page.keyboard.press("ArrowRight")
    assert slider(page) == 12
    for _ in range(3):
        page.keyboard.press("ArrowRight")
    assert slider(page) == 13                # clamped at "now"


def test_play_runs_by_click_and_stops_at_now(open_page, demo_stack):
    page, _ = open_page(reduced_motion="no-preference")
    data = load(page)
    play = page.locator("#graph-play")
    play.click()
    expect(play).to_have_attribute("aria-pressed", "true")
    expect(play).to_have_text("❚❚")
    assert slider(page) == 0                 # from 13 Play starts at 0
    page.wait_for_function("() => document.getElementById('graph-slider').value === '2'")
    # dragging the slider stops it
    page.locator("#graph-slider").fill("5")
    expect(play).to_have_attribute("aria-pressed", "false")
    page.wait_for_timeout(900)
    assert slider(page) == 5
    # resumed, it runs from where it stands up to "now" and stops there
    play.click()
    page.wait_for_function("() => document.getElementById('graph-slider').value === '13'",
                           timeout=15_000)
    expect(play).to_have_attribute("aria-pressed", "false")
    assert stand(page) == "now" and _on_screen(page, data) == _shown_at(data, 13)


def test_reduced_motion_jumps_to_now_and_stills_the_graph(open_page, demo_stack):
    page, _ = open_page()                    # the net's default: reduced motion
    data = load(page)
    page.locator("#graph-slider").fill("3")
    page.locator("#graph-play").click()
    assert slider(page) == 13 and stand(page) == "now"
    expect(page.locator("#graph-play")).to_have_attribute("aria-pressed", "false")
    new = [g for g in node_snapshot(page) if "is-new" in classes(g)]
    assert new and all(g["glow"] and g["ring"] for g in new)
    assert page.evaluate("""() => Array.from(document.querySelectorAll(
      '#graph-svg .gn-ring, #graph-svg .gn-glow')).every(c => getComputedStyle(c).display === 'none')""")
    cross = [line for e, line in zip(data["edges"], edge_snapshot(page)) if e["cross"]]
    assert cross and {line["anim"] for line in cross} == {"none"}
    assert {line["dash"] for line in cross} == {"6px, 4px"}      # still dashed, not moving


def test_with_motion_new_nodes_pulse_and_cross_edges_move(open_page, demo_stack):
    page, _ = open_page(reduced_motion="no-preference")
    data = load(page)
    rings = page.evaluate("""() => Array.from(document.querySelectorAll('#graph-svg .gn-ring'))
      .map(c => [getComputedStyle(c).animationName, getComputedStyle(c).animationDuration])""")
    assert rings and set(map(tuple, rings)) == {("g-ring", "2.2s")}
    glow = page.locator("#graph-svg .gn-glow").first
    assert glow.evaluate("c => getComputedStyle(c).display") != "none"
    assert glow.get_attribute("fill") == "url(#g-glow)"
    cross = [line for e, line in zip(data["edges"], edge_snapshot(page)) if e["cross"]]
    assert {line["anim"] for line in cross} == {"g-dash"}
