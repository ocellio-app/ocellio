"""Projects v3, review a43 (visual): the right column of the project page
reads as one system — "Neighborhood" is a section label above its card like
"Board" and "Content by type" (the ego summary stays the phone's collapse
toggle and is only visually hidden on the desktop, where the card is pinned
open), and the hint under the graph says "Click" where there is a mouse.
"""
from __future__ import annotations

from e2e_stack import page_problems

_VISIBLE_TEXT = """sel => [...document.querySelectorAll(sel)]
  .filter(el => { const r = el.getBoundingClientRect(); return r.width > 1 && r.height > 1; })
  .map(el => el.textContent.trim())"""


def test_side_column_labels_on_the_desktop(open_page, demo_stack):
    page, watch = open_page(width=1440)
    page.goto(f"/projects/{demo_stack.summary.showcase_project_id}", wait_until="networkidle")
    page.wait_for_selector(".ego-svg .ego-node", timeout=10_000)
    assert page.evaluate(_VISIBLE_TEXT, ".pd-side .pv-label") == [
        "Neighborhood", "Board", "Content by type"]
    assert page.evaluate(_VISIBLE_TEXT, ".pd-side .ego-summary") == []
    assert page.locator(".pd-side .ego-info").inner_text() == "Click a node for details."
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_side_column_keeps_the_toggle_on_the_phone(open_page, demo_stack):
    page, watch = open_page(width=390)
    page.goto(f"/projects/{demo_stack.summary.showcase_project_id}", wait_until="networkidle")
    labels = page.evaluate(_VISIBLE_TEXT, ".pd-side .pv-label")
    assert "Neighborhood" not in labels                       # the toggle names it
    assert page.evaluate(_VISIBLE_TEXT, ".pd-side .ego-summary") == ["◎ Neighborhood"]
    assert page_problems(page, watch, demo_stack.summary, width=390) == []
