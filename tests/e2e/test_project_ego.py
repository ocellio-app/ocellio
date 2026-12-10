"""Projekte v3, review a43: the neighbourhood of a project stays legible. Around
a project the inner ring holds every member; ego.js caps it in marks mode
(new nodes and members with an edge into another project first) and counts
the rest in "+n more in the full graph", so no two nodes overlap and the marks
stay visible. The entity page shows its ego without marks (a44: ring 1
uncapped, "+n" only for hidden direct neighbours).
"""
from __future__ import annotations

import itertools
import math
import re

from e2e_stack import page_problems

R_NODE = 11                       # ego.js: visible disc of a non-focus node


def _centres(page) -> list[tuple[float, float]]:
    out = []
    for t in page.locator(".ego-svg g.ego-node").evaluate_all(
            "els => els.map(e => e.getAttribute('transform'))"):
        m = re.fullmatch(r"translate\(([-\d.]+),([-\d.]+)\)", t)
        out.append((float(m.group(1)), float(m.group(2))))
    return out


def test_project_neighbourhood_has_no_overlapping_nodes(open_page, demo_stack):
    page, watch = open_page()
    page.goto(f"/projects/{demo_stack.summary.showcase_project_id}", wait_until="networkidle")
    page.wait_for_selector(".ego-svg .ego-node", timeout=10_000)
    centres = _centres(page)
    assert len(centres) >= 8
    close = [(a, b) for a, b in itertools.combinations(centres, 2)
             if math.dist(a, b) < 2 * R_NODE]
    assert close == []
    # Marks survive the cap: new nodes and edges into other projects.
    assert page.locator(".ego-node.is-new").count() >= 1
    assert page.locator(".ego-svg line.ego-edge.is-cross").count() >= 1
    more = page.locator(".ego-more-link")
    assert re.fullmatch(r"\+\d+ more in the full graph", more.inner_text())
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []
