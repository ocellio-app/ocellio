"""a44 after the acceptance (ADR 06ac77fd): "+n more in the full graph" counts only
neighbours of the focus that the ego does not show. Previously, on the
entity page it also counted the depth-2 nodes — via the part_of neighbour these are the
members of the project ("+38 more" for 10 connections). At 0 nothing
is shown, no "+0". Plus the hint under the graph matching the pointer:
with a mouse "Click a node …", on touch "Tap a node …" (review a43, ego.js reads
``(hover: hover)``).
"""
from __future__ import annotations

import math
import re

from ocellio.auth.sessions import COOKIE_NAME

from e2e_stack import page_problems

# ego.js: centre (180, 180) in viewBox 360; ring 2 has radius 150.
_CENTRE, _R2 = 180.0, 150.0

_DIRECT_JS = """async focus => {
  const r = await fetch('/api/graph?focus=' + focus + '&depth=2', {credentials: 'same-origin'});
  const d = await r.json(), ids = new Set();
  d.edges.forEach(e => { if (e.source === focus) ids.add(e.target);
                         if (e.target === focus) ids.add(e.source); });
  ids.delete(focus);
  return ids.size;
}"""


def _ring1_drawn(page) -> int:
    """Drawn nodes of the inner ring (everything except focus and ring 2)."""
    n = 0
    for t in page.locator(".ego-svg g.ego-node:not(.is-focus)").evaluate_all(
            "els => els.map(e => e.getAttribute('transform'))"):
        x, y = map(float, re.fullmatch(r"translate\(([-\d.]+),([-\d.]+)\)", t).groups())
        if abs(math.dist((x, y), (_CENTRE, _CENTRE)) - _R2) > 1:
            n += 1
    return n


def test_entity_neighbourhood_counts_no_project_members(open_page, demo_stack):
    """The showcase hangs off a large project via part_of: ring 2 is dropped
    because of the 24-node limit, every direct neighbour is in the picture —
    so no "+n" (previously "+38")."""
    page, watch = open_page(width=1440)
    page.goto(f"/entities/{demo_stack.summary.showcase_entity_id}", wait_until="networkidle")
    page.wait_for_selector(".ego-svg .ego-node", timeout=10_000)
    direct = page.evaluate(_DIRECT_JS, demo_stack.summary.showcase_entity_id)
    assert _ring1_drawn(page) == direct >= 3
    assert page.locator(".ego-more-link").count() == 0
    assert page.locator(".ego-more").inner_text().strip() == ""
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_project_neighbourhood_counts_only_hidden_members(open_page, demo_stack):
    """Around a project ring 1 shows at most 16 members; "+n" names exactly
    the remaining direct neighbours, not the depth-2 nodes behind them."""
    page, _watch = open_page(width=1440)
    pid = demo_stack.summary.showcase_project_id
    page.goto(f"/projects/{pid}", wait_until="networkidle")
    page.wait_for_selector(".ego-svg .ego-node", timeout=10_000)
    direct = page.evaluate(_DIRECT_JS, pid)
    hidden = direct - _ring1_drawn(page)
    assert hidden > 0
    assert page.locator(".ego-more-link").inner_text() == f"+{hidden} more in the full graph"


def test_hint_reads_click_with_a_mouse(open_page, demo_stack):
    page, _watch = open_page(width=1440)
    page.goto(f"/entities/{demo_stack.summary.showcase_entity_id}", wait_until="networkidle")
    page.wait_for_selector(".ego-svg .ego-node", timeout=10_000)
    assert page.locator(".ed-ego .ego-info").inner_text() == "Click a node for details."


def test_hint_reads_tap_on_touch(browser, demo_stack):
    """Touch context (``(hover: none)``) like a phone; built like
    e2e_stack.new_context, only with has_touch."""
    ctx = browser.new_context(
        base_url=demo_stack.base_url, viewport={"width": 390, "height": 844},
        device_scale_factor=1, has_touch=True, reduced_motion="reduce",
        locale="de-DE", timezone_id="Europe/Berlin")
    try:
        ctx.clock.set_fixed_time(demo_stack.summary.now)
        ctx.add_cookies([{"name": COOKIE_NAME, "value": demo_stack.session_token,
                          "url": demo_stack.base_url, "httpOnly": True, "secure": True,
                          "sameSite": "Lax"}])
        page = ctx.new_page()
        page.goto(f"/entities/{demo_stack.summary.showcase_entity_id}",
                  wait_until="networkidle")
        page.wait_for_selector(".ego-svg .ego-node", timeout=10_000)
        assert page.locator(".ed-ego .ego-info").inner_text() == "Tap a node for details."
    finally:
        ctx.close()
