"""Puls v3 (a41) in the browser — the follow-up release T promised: feed
expander with lazily loaded neighbours (feedx.js), tile sparklines, a tile
click switching the feed, 390 px without sideways scroll while things are
open, and the secret staying out of everything the expander fetches.
"""
from __future__ import annotations

import re

import pytest

from e2e_stack import page_problems

WIDTHS = (390, 1440)


def _open_rows(page, *, limit: int = 6) -> int:
    """Open feed rows until one shows a neighbour chip; returns the chip count."""
    rows = page.locator("#verlauf details.feed-x")
    for i in range(min(limit, rows.count())):
        row = rows.nth(i)
        row.locator("summary").click()
        slots = row.locator("[data-nb-for]")
        for j in range(slots.count()):
            slot = slots.nth(j)
            page.wait_for_function(
                "el => ['done', 'error'].includes(el.getAttribute('data-nb-state'))",
                arg=slot.element_handle(), timeout=10_000)
            assert slot.get_attribute("data-nb-state") == "done"
        chips = page.locator("#verlauf details.feed-x[open] .nb-chip").count()
        if chips:
            return chips
    return 0


@pytest.mark.parametrize("width", WIDTHS)
def test_feed_row_expands_and_loads_neighbours(open_page, demo_stack, width):
    page, watch = open_page(width=width)
    page.goto("/pulse", wait_until="networkidle")
    chips = _open_rows(page)
    assert 1 <= chips
    opened = page.locator("#verlauf details.feed-x[open]").first
    assert opened.locator(".fx-panel").is_visible()
    assert opened.locator(".fx-item a[href^='/entities/']").count() >= 1
    # Chips link to entities and never show more than four per entry.
    for box in opened.locator(".fx-nbs").all():
        assert box.locator(".nb-chip").count() <= 4
    assert page_problems(page, watch, demo_stack.summary, width=width) == []


@pytest.mark.parametrize("width", WIDTHS)
def test_tiles_show_a_sparkline(open_page, demo_stack, width):
    page, watch = open_page(width=width)
    page.goto("/pulse", wait_until="networkidle")
    tiles = page.locator(".pv-tiles a.tile")
    assert 1 <= tiles.count() <= 9                       # max. 8 projects + "No project"
    heights = []
    for i in range(tiles.count()):
        spark = tiles.nth(i).locator(".spark")
        assert spark.is_visible()
        bars = spark.locator(".spark-bar")
        assert bars.count() == 14
        heights += [bars.nth(k).bounding_box()["height"] for k in range(14)]
    assert min(heights) >= 2 and max(heights) <= 26.5   # stub … full height
    assert max(heights) > 2                             # the seed has activity
    assert page_problems(page, watch, demo_stack.summary, width=width) == []


def test_tile_keeps_the_when_and_quiet_days_stay_idle(open_page, demo_stack):
    """Review RC: the "last activity" line ended in "· 1 h ago" and the ellipsis always
    cut it at 1440 px; now only the text part shortens. A recent bar in accent
    only on a day with activity (h-0 is the 2-px stub)."""
    page, watch = open_page(width=1440)
    page.goto("/pulse", wait_until="networkidle")
    lasts = page.locator(".pv-tiles a.tile .tile-last")
    assert lasts.count() >= 2
    for i in range(lasts.count()):
        box = lasts.nth(i).bounding_box()
        rel = lasts.nth(i).locator(".tile-last-rel")
        rbox = rel.bounding_box()
        assert rel.inner_text().startswith("· ")
        assert rbox["x"] + rbox["width"] <= box["x"] + box["width"] + 0.5
        assert rel.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert page.locator(".spark-bar.is-recent.h-0").count() == 0
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_tile_click_switches_the_feed(open_page, demo_stack):
    page, watch = open_page()
    page.goto("/pulse", wait_until="networkidle")
    selected = page.locator(".pv-tiles a.tile.is-sel")
    assert selected.count() == 1
    other = page.locator(".pv-tiles a.tile:not(.is-sel):not(.tile-orphan)").first
    title = other.locator(".tile-title").inner_text()
    href = other.get_attribute("href")
    pid = re.search(r"projekt=([0-9a-f-]{36})", href).group(1)
    other.click()
    page.wait_for_url(re.compile(rf"projekt={pid}"))
    page.wait_for_load_state("networkidle")
    now_selected = page.locator(".pv-tiles a.tile.is-sel")
    assert now_selected.count() == 1
    assert now_selected.locator(".tile-title").inner_text() == title
    label = page.locator("#verlauf > .pv-label").text_content()   # not uppercased
    assert title in label and "History" in label
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_no_sideways_scroll_at_390_with_things_open(open_page, demo_stack):
    page, watch = open_page(width=390)
    page.goto("/pulse", wait_until="networkidle")
    _open_rows(page, limit=3)
    page.locator(".pv-dd summary").first.click()
    assert page.locator(".pv-dd[open] .pv-dd-panel").is_visible()
    assert watch.horizontal_overflow() <= 0
    assert page_problems(page, watch, demo_stack.summary, width=390) == []


def test_secret_stays_out_of_the_expander(open_page, demo_stack):
    """The secret's own project: open every row, let every neighbour request
    finish, then no needle may show in the DOM or in any response (the ego
    payloads the expander fetched included)."""
    s = demo_stack.summary
    page, watch = open_page()
    page.goto(f"/pulse?projekt={s.secret_project_id}&alle=1", wait_until="networkidle")
    rows = page.locator("#verlauf details.feed-x")
    assert rows.count() >= 1
    for i in range(rows.count()):
        rows.nth(i).locator("summary").click()
    page.wait_for_function(
        "() => [...document.querySelectorAll('#verlauf [data-nb-for]')]"
        ".every(el => ['done', 'error'].includes(el.getAttribute('data-nb-state')))",
        timeout=15_000)
    assert page.locator("#verlauf [data-nb-state='error']").count() == 0
    assert page_problems(page, watch, s, width=1440) == []


def test_filter_dropdowns_close_each_other_and_on_outside_click(open_page, demo_stack):
    page, watch = open_page()
    page.goto("/pulse", wait_until="networkidle")
    actor, typ = page.locator(".pv-dd").nth(0), page.locator(".pv-dd").nth(1)
    actor.locator("summary").click()
    assert actor.get_attribute("open") is not None
    typ.locator("summary").click()
    assert typ.get_attribute("open") is not None
    assert actor.get_attribute("open") is None            # only one panel at a time
    page.locator("h1").click()                            # outside
    assert typ.get_attribute("open") is None
    typ.locator("summary").click()
    page.keyboard.press("Escape")
    assert typ.get_attribute("open") is None
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []
