"""Acceptance a43, question 1 (owner 2026-10-08): on the desktop the edge
explorer shows 15 rows first, then "show N more edges" — the same
:target mechanism as the ten rows on the phone. Filters, "load 50 more"
and expanding a row keep working.
"""
from __future__ import annotations

import re

from e2e_stack import page_problems

ROWS = "#kanten details.kx-row"
VISIBLE = "els => els.filter(e => e.getClientRects().length).length"


def test_desktop_shows_fifteen_rows_then_the_rest(open_page, demo_stack):
    page, watch = open_page(width=1440)
    page.goto(f"/projects/{demo_stack.summary.showcase_project_id}", wait_until="networkidle")
    rows = page.locator(ROWS)
    total = rows.count()
    assert total > 15
    assert rows.evaluate_all(VISIBLE) == 15
    assert page.locator(".kx-mobile-more").evaluate("el => el.getClientRects().length") == 0
    more = page.locator(".kx-desk-more a")
    assert more.inner_text() == f"show {total - 15} more edges"
    # The project history now starts right below the explorer card.
    card = page.locator("#kanten-alle").bounding_box()
    feed = page.locator(".pd-feed-sec").bounding_box()
    assert 0 <= feed["y"] - (card["y"] + card["height"]) < 60
    more.click()
    page.wait_for_function(
        "n => [...document.querySelectorAll('#kanten details.kx-row')]"
        ".filter(e => e.getClientRects().length).length === n", arg=total)
    assert not more.is_visible()
    # A row beyond the first fifteen still expands to its provenance.
    late = rows.nth(15)
    late.locator("summary").click()
    assert late.locator(".kx-panel").is_visible()
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_filters_reset_the_desktop_rows(open_page, demo_stack):
    page, watch = open_page(width=1440)
    pid = demo_stack.summary.showcase_project_id
    page.goto(f"/projects/{pid}#kanten-alle", wait_until="networkidle")
    assert page.locator(ROWS).evaluate_all(VISIBLE) == page.locator(ROWS).count()
    page.locator(".kx-pill", has_text="Between projects").click()
    page.wait_for_url(re.compile(r"[?&]kanten=cross#kanten$"))
    shown = page.locator(ROWS).evaluate_all(VISIBLE)
    assert shown == min(15, page.locator(ROWS).count())
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []
