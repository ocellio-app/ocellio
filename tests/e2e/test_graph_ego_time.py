"""Graph v3 review a47: the time travel of the ego graph (/graph?focus=)
shows at each stage what as_of at that moment shows — a former neighbour,
reachable only over an edge that ended in the 14 days, included. "Jetzt"
stays the plain ego graph. The slider steps stay client-side (no request).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from urllib.parse import urlencode

from e2e_stack import page_problems
from graph_net import edge_snapshot, graph_requests, load, node_snapshot


def _t(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


def _on_screen(page, data: dict) -> tuple[set[str], set[str]]:
    nodes = {g["id"] for g in node_snapshot(page) if g["display"] == ""}
    edges = {e["id"] for e, line in zip(data["edges"], edge_snapshot(page))
             if line["display"] == ""}
    return nodes, edges


def _api(page, **params) -> dict:
    r = page.request.get("/api/graph?" + urlencode(params))
    assert r.ok, r.status
    return r.json()


def _former_neighbour(full: dict) -> tuple[dict, str, str]:
    """An edge that ended in the window whose end is no neighbour of "now"."""
    running = {frozenset((e["source"], e["target"])) for e in full["edges"] if not e["valid_to"]}
    for e in full["edges"]:
        if not e["valid_to"]:
            continue
        focus, peer = e["source"], e["target"]
        now_peers = {x for pair in running if focus in pair for x in pair}
        if peer not in now_peers:
            return e, focus, peer
    raise AssertionError("demo seed without a former neighbour in the window")


def test_an_ego_stage_shows_the_former_neighbour_like_as_of(open_page, demo_stack):
    page, watch = open_page()
    full = load(page)
    edge, focus, peer = _former_neighbour(full)
    data = load(page, f"/graph?focus={focus}&depth=1")
    stages = data["meta"]["timeline"]["stages"]
    k = max(i for i, s in enumerate(stages[:-1])
            if _t(edge["valid_from"]) < _t(s["at"]) <= _t(edge["valid_to"]))
    as_of = _t(stages[k]["at"]) - timedelta(microseconds=1)
    past = _api(page, focus=focus, depth=1, as_of=as_of.isoformat())
    want_nodes = {n["id"] for n in past["nodes"] if _t(n["created_at"]) <= as_of}
    want_edges = {e["id"] for e in past["edges"]
                  if e["source"] in want_nodes and e["target"] in want_nodes}
    seen = graph_requests(page)
    page.locator("#graph-slider").fill(str(k))
    assert _on_screen(page, data) == (want_nodes, want_edges)
    assert peer in want_nodes and edge["id"] in want_edges
    # "now" is the plain ego graph again: the former neighbour steps back
    page.locator("#graph-slider").fill("13")
    plain = _api(page, focus=focus, depth=1)
    assert _on_screen(page, data) == ({n["id"] for n in plain["nodes"]},
                                      {e["id"] for e in plain["edges"]})
    assert peer not in _on_screen(page, data)[0]
    assert seen == []
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []
