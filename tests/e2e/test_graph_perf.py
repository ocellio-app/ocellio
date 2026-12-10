"""Graph v3 review a47: the layout settles before the first paint and blocks
the main thread while it does — with d3's 300 ticks 1.1 s at 1000 nodes and
2.5 s at 2000 (the /api/graph default limit). The tick budget now shrinks
with the node count; this pins the bound on a synthetic payload of 1000
nodes / 2000 edges in 20 projects and that the layout still cools down
completely. Measured on the dev machine (2026-10-01, renderGraph): 1000
nodes ~390 ms (before 1050), 2000 nodes ~545 ms (before 2540).

The budget fits that class of machine. Slower hardware sets its own with
OCELLIO_E2E_PERF_BUDGET_MS (owner decision 2026-11-28; a Raspberry Pi 5 needs
about 1.3 s, so it runs with 1500), so the test stays a guard against
regressions there too instead of being red or skipped."""
from __future__ import annotations

import json
import os

import pytest

from graph_net import is_graph

BUDGET_MS = int(os.environ.get("OCELLIO_E2E_PERF_BUDGET_MS", "600"))


def _payload(n_nodes: int) -> str:
    projects = [{"id": f"p{i}", "title": f"Project {i}", "pj_idx": i % 5,
                 "has_new": i % 2 == 0, "node_count": n_nodes // 20} for i in range(20)]
    nodes = [{"id": f"n{i}", "title": f"Node {i}", "kind": "concept", "context": "dev",
              "edge_count": 3, "is_orphan": False, "project_id": f"p{i % 20}",
              "pj_idx": (i % 20) % 5, "created_at": "2026-09-01T10:00:00+00:00",
              "created_label": "1 Sep", "is_new": i % 50 == 0, "quiet": False}
             for i in range(n_nodes)]
    edges = []
    for j in range(2 * n_nodes):
        a, b = j % n_nodes, (j * 7 + 13) % n_nodes
        edges.append({"id": f"e{j}", "source": f"n{a}", "target": f"n{b}",
                      "relation": "mentions", "created_at": "2026-09-02T10:00:00+00:00",
                      "is_new": False, "cross": a % 20 != b % 20,
                      "valid_from": "2026-09-02T10:00:00+00:00", "valid_to": None})
    stages = [{"at": f"2026-09-{16 + k:02d}T22:00:00+00:00", "label": f"{17 + k} Sep"}
              for k in range(13)] + [{"at": "2026-09-29T14:30:00+00:00", "label": "now"}]
    return json.dumps({"nodes": nodes, "edges": edges, "meta": {
        "total_entities": n_nodes, "total_edges": len(edges), "orphan_count": 0,
        "context": None, "dropped_edges": 0, "focus": None, "depth": None,
        "truncated": False, "as_of": None, "as_of_label": None, "projects": projects,
        "since": None, "timeline": {"stages": stages, "first_label": "17 Sep",
                                    "last_label": "today", "marker_stage": None,
                                    "marker_pos": None}}})


@pytest.mark.parametrize("n_nodes", [1000])
def test_a_big_graph_renders_within_the_budget(open_page, demo_stack, n_nodes):
    page, _ = open_page()
    body = _payload(n_nodes)
    page.route(lambda url: is_graph(url),
               lambda route: route.fulfill(status=200, body=body, content_type="application/json"))
    page.goto("/graph", wait_until="domcontentloaded")
    page.wait_for_function("n => document.querySelectorAll('#graph-svg g.gn').length === n",
                           arg=n_nodes, timeout=60_000)
    runs = page.evaluate("""() => {
      const G = window.ocellioGraph, out = [];
      for (let i = 0; i < 3; i++) {
        const t = performance.now();
        G.renderGraph(document.getElementById('graph-container'),
                      document.getElementById('graph-svg'), document.getElementById('graph-tooltip'));
        out.push(performance.now() - t);
      }
      return {ms: out, alpha: G.state.sim.alpha(), min: G.state.sim.alphaMin()};
    }""")
    assert min(runs["ms"]) < BUDGET_MS, runs
    assert runs["alpha"] <= runs["min"] * 1.001, runs   # cooled down, not cut off
