"""a43, legibility of the neighborhood on the project page (marks mode):

- Ring 2 — the members of other projects (cut to CROSS_KEEP once ring 2 is
  otherwise hidden) — sits next to its
  neighbour on ring 1 (ego-ring2.js): an edge between the rings stays outside
  the inner circle instead of cutting across the focus. Spread evenly, the
  coloured edges ran through the middle (closest 39 of 360 units).
- The initials render at 12 px or more and read at 4.5:1 or more on their
  disc in both themes (readability.py composites the 20 % tint of the disc).
"""
from __future__ import annotations

import pytest

from e2e_stack import page_problems
from readability import problems, scan

# Distance of a segment from the centre of the ego (viewBox 360, centre 180);
# edges at the focus and the faded chords between two ring-1 nodes left out.
_EDGE_DIST = r"""() => [...document.querySelectorAll('.pd-ego .ego-svg line.ego-edge')]
  .filter(l => !l.classList.contains('is-chord')).map(l => {
    const [x1, y1, x2, y2] = ['x1', 'y1', 'x2', 'y2'].map(a => +l.getAttribute(a));
    if (Math.hypot(x1 - 180, y1 - 180) < 1 || Math.hypot(x2 - 180, y2 - 180) < 1) return null;
    const dx = x2 - x1, dy = y2 - y1;
    const t = Math.max(0, Math.min(1, ((180 - x1) * dx + (180 - y1) * dy) / (dx * dx + dy * dy)));
    return Math.hypot(x1 + t * dx - 180, y1 + t * dy - 180); }).filter(d => d !== null)"""


def _ego(open_page, demo_stack, width, theme):
    page, watch = open_page(width=width, theme=theme)
    page.goto(f"/projects/{demo_stack.summary.showcase_project_id}", wait_until="networkidle")
    # Open to be safe: a collapsed <details> only loads the ego when opened.
    page.evaluate("() => document.querySelectorAll('.pd-ego details').forEach(d => { d.open = true; })")
    page.wait_for_selector(".pd-ego .ego-svg .ego-node", state="attached", timeout=10_000)
    page.wait_for_load_state("networkidle")
    return page, watch


def test_neighbourhood_draws_no_edge_across_its_middle(open_page, demo_stack):
    page, watch = _ego(open_page, demo_stack, 1440, "light")
    dists = page.evaluate(_EDGE_DIST)
    assert len(dists) >= 4
    assert min(dists) >= 60, sorted(dists)[:6]
    assert page.locator(".pd-ego .ego-edge.is-cross").count() >= 4
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


INITIAL_CASES = [(w, t) for w in (1440, 390, 375, 360) for t in ("light", "dark")]


# 375 and 360 px (Review a43): the SVG is viewport − 98 px wide on phones, 15
# units rendered below 12 px there; the phone block draws them with 17.
@pytest.mark.parametrize(("width", "theme"), INITIAL_CASES,
                         ids=[f"{w}-{t}" for w, t in INITIAL_CASES])
def test_initials_are_large_and_contrasty(open_page, demo_stack, width, theme):
    page, watch = _ego(open_page, demo_stack, width, theme)
    rows = scan(page, ".pd-ego .ego-svg *")
    assert len(rows) >= 8 and {r["cls"] for r in rows} == {"ego-initial"}
    assert problems(rows) == []
    assert page_problems(page, watch, demo_stack.summary, width=width) == []


# alignRing2 itself with the inputs the review found (Review a43), on the
# loaded module: ring 1 as ego.js places it (R1 96, start at 12 o'clock),
# ring 2 at R2 150; per case the worst distance of an edge from the centre and
# the closest pair on ring 2.
_ALIGN = r"""([n1, links, sep]) => {
  const C = 180, R1 = 96, R2 = 150, pos = {}, on1 = {}, edges = [];
  const ring = (ids, r) => ids.forEach((id, i) => { const a = -Math.PI / 2 + 2 * Math.PI * i / ids.length;
    pos[id] = {x: C + r * Math.cos(a), y: C + r * Math.sin(a)}; });
  const s1 = [...Array(n1).keys()].map(i => 'a' + i), s2 = links.map((_, j) => 'b' + j);
  ring(s1, R1); ring(s2, R2); s1.forEach(id => { on1[id] = 1; });
  links.forEach((ls, j) => ls.forEach(i => edges.push({source: 'b' + j, target: 'a' + i})));
  window.OcellioEgo.alignRing2(s2.map(id => ({id})), on1, edges, pos, C, R2, sep);
  const dist = e => { const p = pos[e.source], q = pos[e.target], dx = q.x - p.x, dy = q.y - p.y;
    const t = Math.max(0, Math.min(1, ((C - p.x) * dx + (C - p.y) * dy) / (dx * dx + dy * dy)));
    return Math.hypot(p.x + t * dx - C, p.y + t * dy - C); };
  let chord = Infinity;
  s2.forEach((u, i) => s2.slice(i + 1).forEach(v =>
    { chord = Math.min(chord, Math.hypot(pos[u].x - pos[v].x, pos[u].y - pos[v].y)); }));
  return {edge: Math.min(...edges.map(dist)), chord: s2.length > 1 ? chord : null};
}"""


@pytest.mark.parametrize(("n1", "links", "edge_min", "chord_min", "sep"), [
    (2, [[0, 1]], 80, None, 0),              # two opposite neighbours: beside both
    (16, [[0, 8]], 80, None, 0),             # the same on a full ring 1
    (4, [[1, 1, 3]], 80, None, 0),           # a duplicate edge must not pull
    (8, [[0], [0], [0]], 90, 43.99, 0),      # three on one hub, tap circles apart
    (8, [[0], [0], [0]], 90, 61.99, 62),     # phone: larger tap circles (a44 hitRadius)
    (16, [[0]] * 16, 50, 43.99, 0),          # sixteen on one hub (CROSS_KEEP); 17+ on
                                             # one hub pass closer (documented limit)
], ids=["opposite", "opposite-16", "duplicate-edge", "hub-3", "hub-3-phone", "hub-16"])
def test_ring2_alignment_keeps_edges_off_the_centre(open_page, demo_stack, n1, links,
                                                     edge_min, chord_min, sep):
    page, _ = _ego(open_page, demo_stack, 1440, "light")
    got = page.evaluate(_ALIGN, [n1, links, sep])
    assert got["edge"] >= edge_min, got
    if chord_min is not None:
        assert got["chord"] >= chord_min, got
