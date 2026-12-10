"""Graph v3 visual review a47: text on the canvas stays legible and says what
it belongs to.

- Hull captions (title + "{n} nodes") sit in their own layer above the
  nodes, next to their hull where no other hull is: no caption touches a
  foreign hull circle or another caption at the start view (1440 and 1280).
  The nodes without a project get the caption "No project".
- Node labels never overlap each other or a caption; at the start zoom the
  new nodes carry theirs (capped), not none at all.
- Selecting a node frames it with its neighbours at zoom 0.9 … 1.4; the
  visible neighbour labels and relation pills do not overlap, dimmed nodes
  show no label, the pills lie above the nodes.
- Review RC: the pills of a selection come right after its label — in the
  demo's densest hub at least three of four pills on screen show (before:
  none), none on a node of the selection. In the focus and time views (the
  end of "In the full graph ↗" and "State at this point ↗") no label sits
  on a foreign node, the project node included.
"""
from __future__ import annotations

import pytest

from graph_net import index_of, load, select, settle

_BOXES = """() => {
  const rect = el => { const r = el.getBoundingClientRect();
                       return [r.left, r.top, r.right, r.bottom]; };
  const shown = el => el.getClientRects().length > 0 && getComputedStyle(el).display !== 'none';
  const caps = Array.from(document.querySelectorAll('#graph-svg .g-hull-label'))
    .filter(shown).map(a => ({id: a.getAttribute('data-project'), box: rect(a),
                              title: a.querySelector('.g-hull-t').textContent}));
  const hulls = Array.from(document.querySelectorAll('#graph-svg a.g-hull'))
    .filter(shown).map(a => { const r = a.querySelector('circle').getBoundingClientRect();
      return {id: a.getAttribute('data-project'), x: (r.left + r.right) / 2,
              y: (r.top + r.bottom) / 2, r: r.width / 2}; });
  const labels = Array.from(document.querySelectorAll('#graph-svg g.gn')).map(g => {
    const l = document.querySelector('#graph-svg text.gn-l[data-for="' + CSS.escape(g.getAttribute('data-id')) + '"]');
    return {id: g.getAttribute('data-id'), cls: g.getAttribute('class'),
            on: !!l && shown(g) && shown(l), box: l && shown(g) && shown(l) ? rect(l) : null};
  });
  const pills = Array.from(document.querySelectorAll('#graph-svg .g-pill'))
    .filter(shown).map(p => rect(p.querySelector('rect')));
  const order = Array.from(document.getElementById('graph-root').children)
    .map(c => c.getAttribute('class'));
  return {caps, hulls, labels, pills, order};
}"""


def _overlap(a, b, slack: float = 0.5) -> bool:
    return a[0] + slack < b[2] and b[0] + slack < a[2] and a[1] + slack < b[3] and b[1] + slack < a[3]


def _touches(box, c) -> bool:
    dx = max(box[0] - c["x"], 0, c["x"] - box[2])
    dy = max(box[1] - c["y"], 0, c["y"] - box[3])
    return dx * dx + dy * dy < (c["r"] - 0.5) ** 2


def _pairs(boxes):
    return [(i, j) for i in range(len(boxes)) for j in range(i + 1, len(boxes))
            if _overlap(boxes[i], boxes[j])]


@pytest.mark.parametrize("width", [1440, 1280])
def test_captions_stand_free_at_the_start_view(open_page, demo_stack, width):
    page, _ = open_page(width=width)
    data = load(page)
    s = page.evaluate(_BOXES)
    assert s["order"] == ["g-hulls", "g-edges", "g-nodes", "g-labels", "g-hull-labels", "g-pills"]
    assert len(s["caps"]) == len(s["hulls"]) + 1            # + "No project"
    assert any(c["title"] == "No project" and c["id"] is None for c in s["caps"])
    assert any(not n["project_id"] for n in data["nodes"])
    foreign = [(c["title"], h["id"]) for c in s["caps"] for h in s["hulls"]
               if h["id"] != c["id"] and _touches(c["box"], h)]
    assert foreign == []
    assert _pairs([c["box"] for c in s["caps"]]) == []
    # node labels: the new nodes carry theirs far out, nothing overlaps
    shown = [n for n in s["labels"] if n["on"]]
    assert shown and all("is-new" in n["cls"] for n in shown)
    boxes = [n["box"] for n in shown]
    assert _pairs(boxes) == []
    assert [(b, c["title"]) for b in boxes for c in s["caps"] if _overlap(b, c["box"])] == []


def test_a_selection_frames_its_neighbours_without_overlap(open_page, demo_stack):
    hub = demo_stack.summary.showcase_entity_id
    page, _ = open_page()
    data = load(page)
    select(page, index_of(data, hub))
    page.wait_for_function("() => { const k = d3.zoomTransform(document.getElementById('graph-svg')).k;"
                           " return k >= 0.9 && k <= 1.4; }")
    page.wait_for_timeout(500)                               # transition done (reduced: 0 ms)
    s = page.evaluate(_BOXES)
    dim = [n for n in s["labels"] if "is-dim" in n["cls"]]
    assert dim and not any(n["on"] for n in dim)
    near = [n for n in s["labels"] if n["on"]]
    assert any(n["id"] == hub for n in near) and len(near) >= 3
    boxes = [n["box"] for n in near] + s["pills"]
    assert s["pills"] and _pairs(boxes) == []
    assert s["order"].index("g-pills") > s["order"].index("g-nodes")


_ON_NODES = """() => {
  const shown = el => el.getClientRects().length > 0 && getComputedStyle(el).display !== 'none';
  const nodes = Array.from(document.querySelectorAll('#graph-svg g.gn')).filter(shown).map(g => {
    const c = g.querySelector('circle').getBoundingClientRect();
    return {id: g.getAttribute('data-id'), cls: g.getAttribute('class'),
            x: (c.left + c.right) / 2, y: (c.top + c.bottom) / 2, r: c.width / 2}; });
  const hit = (b, n) => { const dx = Math.max(b.left - n.x, 0, n.x - b.right),
                                dy = Math.max(b.top - n.y, 0, n.y - b.bottom);
                          return dx * dx + dy * dy < (n.r - 0.5) ** 2; };
  const labels = Array.from(document.querySelectorAll('#graph-svg text.gn-l')).filter(shown);
  const pills = Array.from(document.querySelectorAll('#graph-svg .g-pill')).filter(shown);
  return {
    labels: labels.length,
    onNodes: labels.flatMap(l => nodes.filter(n => n.id !== l.getAttribute('data-for')
                                                   && hit(l.getBoundingClientRect(), n))
                                      .map(n => [l.textContent, n.cls])),
    pillsOnKeys: pills.flatMap(p => nodes.filter(n => !/is-dim/.test(n.cls)
                                                      && hit(p.querySelector('rect').getBoundingClientRect(), n))
                                         .map(n => [p.textContent, n.cls])),
  };
}"""

# Pills whose edge middle is on the canvas: (shown, on screen).
_PILLS_IN_VIEW = """() => {
  const S = window.ocellioGraph.state, svg = document.getElementById('graph-svg');
  const b = svg.getBoundingClientRect(), t = d3.zoomTransform(svg);
  const on = S.view.pills.filter(p => {
    const x = b.left + t.applyX((p.link.source.x + p.link.target.x) / 2);
    const y = b.top + t.applyY((p.link.source.y + p.link.target.y) / 2);
    return x >= b.left && x <= b.right && y >= b.top && y <= b.bottom; });
  return [on.filter(p => !p.g.classList.contains('is-hidden')).length, on.length];
}"""


def test_selection_pills_come_first_and_keep_off_its_nodes(open_page, demo_stack):
    hub = demo_stack.summary.showcase_entity_id
    page, _ = open_page()
    data = load(page)
    select(page, index_of(data, hub))
    page.wait_for_function("() => { const k = d3.zoomTransform(document.getElementById('graph-svg')).k;"
                           " return k >= 0.9 && k <= 1.4; }")
    page.wait_for_timeout(500)
    shown, on_screen = page.evaluate(_PILLS_IN_VIEW)
    assert on_screen >= 4 and shown * 4 >= on_screen * 3, (shown, on_screen)
    s = page.evaluate(_ON_NODES)
    assert s["pillsOnKeys"] == []


@pytest.mark.parametrize("query", ["focus={project}&depth=2",
                                   "as_of=2026-09-29T10%3A40%3A00%2B00%3A00&focus={project}"])
def test_focus_and_time_views_keep_labels_off_foreign_nodes(open_page, demo_stack, query):
    page, _ = open_page()
    load(page, "/graph?" + query.format(project=demo_stack.summary.showcase_project_id))
    settle(page)
    s = page.evaluate(_ON_NODES)
    assert s["labels"] >= 1 and s["onNodes"] == []
