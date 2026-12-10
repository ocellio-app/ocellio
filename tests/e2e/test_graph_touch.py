"""Graph v3 review a47: below 768 px every control of /graph is a 44 px touch
target (UX spec §5.6 addendum, a41 lesson: text links too). /graph stays a
desktop route (ADR G5), but the entity history links reach it on the phone.
Checked with the filter open and two nodes selected (trail chips); a control
inside a label counts with the label's box (the label is the target)."""
from __future__ import annotations

from graph_net import index_of, load, select

_TARGETS = """() => {
  const seen = new Set(), out = [];
  const q = '.graph-layout button, .graph-layout a[href], .graph-layout select, '
          + '.graph-layout input, .graph-layout label.graph-kind-row';
  document.querySelectorAll(q).forEach(el => {
    if (el.closest('svg')) return;                    // hull links are drawings
    const t = el.closest('label') || el;
    if (seen.has(t)) return;
    seen.add(t);
    const r = t.getBoundingClientRect();
    if (!r.width || !r.height || getComputedStyle(t).visibility === 'hidden') return;
    out.push([t.tagName.toLowerCase() + (t.id ? '#' + t.id : '') + '.' + t.className,
              Math.round(r.width), Math.round(r.height)]);
  });
  return out;
}"""


def test_every_graph_control_is_44px_at_390(open_page, demo_stack):
    hub = demo_stack.summary.showcase_entity_id
    page, _ = open_page(width=390)
    data = load(page, f"/graph?focus={hub}&depth=1")
    page.locator("[data-legend-toggle]").click()
    peer = next(e["target"] if e["source"] == hub else e["source"] for e in data["edges"]
                if hub in (e["source"], e["target"]) and not e["valid_to"])
    select(page, index_of(data, hub))
    select(page, index_of(data, peer))
    page.wait_for_function("() => document.querySelectorAll('.graph-trail-chip').length >= 2")
    targets = page.evaluate(_TARGETS)
    names = " ".join(t[0] for t in targets)
    for want in ("graph-slider", "graph-trail-chip", "graph-meta-back", "graph-context-filter",
                 "graph-asof-date", "graph-kind-row", "gp-close", "gp-open"):
        assert want in names, want
    small = [t for t in targets if t[1] < 44 or t[2] < 44]
    assert small == []
