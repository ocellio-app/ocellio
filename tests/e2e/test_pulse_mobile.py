"""Puls v3 at 390 px — the review a41 findings as browser checks: touch targets
of at least 44 px (Plan F, Spec §6) for the links in an open expander, under
"Between projects" and for "Load the last 14 days"; neighbour chips whose
enlarged hit areas never overlap; relation labels that never squeeze into the
chip title; feed rows that show the entry title instead of clamping it away;
compact tiles so the feed starts early.
"""
from __future__ import annotations

import pytest

from e2e_stack import page_problems

MIN_TAP = 44


def _open_rows_with_chips(page, *, limit: int = 8) -> None:
    rows = page.locator("#verlauf details.feed-x")
    for i in range(min(limit, rows.count())):
        rows.nth(i).locator("summary").click()
    page.wait_for_function(
        "() => [...document.querySelectorAll('#verlauf details[open] [data-nb-for]')]"
        ".every(el => ['done', 'error'].includes(el.getAttribute('data-nb-state')))",
        timeout=15_000)
    assert page.locator("#verlauf details[open] .nb-chip").count() >= 2


def _heights(page, selector: str) -> list[tuple[str, float]]:
    return page.evaluate(
        """sel => [...document.querySelectorAll(sel)]
             .filter(el => el.getClientRects().length)
             .map(el => [el.textContent.trim().slice(0, 40),
                         el.getBoundingClientRect().height])""", selector)


def test_links_are_touch_targets_at_390(open_page, demo_stack):
    page, watch = open_page(width=390)
    page.goto("/pulse", wait_until="networkidle")
    _open_rows_with_chips(page)
    for sel in ("#verlauf details[open] .fx-item-title a", "#verlauf details[open] .fx-foot a",
                ".btw-txt a", ".fx-older a", ".pv-label-link"):
        found = _heights(page, sel)
        assert found, sel
        small = [(t, h) for t, h in found if h < MIN_TAP - 0.5]
        assert small == [], sel
    assert page_problems(page, watch, demo_stack.summary, width=390) == []


def test_chip_hit_areas_reach_44px_without_overlap(open_page, demo_stack):
    page, _watch = open_page(width=390)
    page.goto("/pulse", wait_until="networkidle")
    _open_rows_with_chips(page)
    misses = page.evaluate(
        """() => {
          const out = [];
          for (const chip of document.querySelectorAll('#verlauf details[open] .nb-chip')) {
            const b = chip.getBoundingClientRect();
            if (!b.height) continue;
            chip.scrollIntoView({block: 'center'});
            const r = chip.getBoundingClientRect();
            const x = r.left + r.width / 2;
            // Top and bottom edge of a 44 px hit area around the chip centre.
            const half = 44 / 2 - 1;
            const mid = r.top + r.height / 2;
            for (const y of [mid - half, mid + half]) {
              const hit = document.elementFromPoint(x, y);
              if (!hit || hit.closest('.nb-chip') !== chip)
                out.push([chip.textContent.trim().slice(0, 30), Math.round(y - r.top)]);
            }
          }
          return out;
        }""")
    assert misses == []


@pytest.mark.parametrize("width", (390, 1440))
def test_relation_label_is_never_squeezed(open_page, demo_stack, width):
    page, _watch = open_page(width=width)
    page.goto("/pulse", wait_until="networkidle")
    _open_rows_with_chips(page)
    squeezed = page.evaluate(
        """() => [...document.querySelectorAll('#verlauf details[open] .nb-chip .rel-label')]
             .filter(el => el.scrollWidth > el.clientWidth + 0.5)
             .map(el => el.textContent)""")
    assert squeezed == []


def test_feed_rows_show_the_entry_title_at_390(open_page, demo_stack):
    """The first line of every entry title lies inside the row's clipping box
    and shows at least 100 px of it (or all of a shorter title)."""
    page, _watch = open_page(width=390)
    page.goto("/pulse?alle=1", wait_until="networkidle")
    hidden = page.evaluate(
        """() => {
          const out = [];
          for (const first of document.querySelectorAll('#verlauf .fx-row .fx-first')) {
            let clip = first.parentElement;
            while (clip && getComputedStyle(clip).overflow === 'visible')
              clip = clip.parentElement;
            const box = clip.getBoundingClientRect();
            const r = first.getClientRects()[0];
            const inside = r.top >= box.top - 1 && r.bottom <= box.bottom + 1;
            const shown = inside ? Math.min(r.right, box.right - 12) - r.left : 0;
            if (shown < Math.min(100, r.width - 1))
              out.push([first.textContent.slice(0, 30), Math.round(shown)]);
          }
          return out;
        }""")
    assert page.locator("#verlauf .fx-row").count() >= 10
    assert hidden == []


def test_tiles_are_compact_at_390(open_page, demo_stack):
    page, _watch = open_page(width=390)
    page.goto("/pulse", wait_until="networkidle")
    tiles = page.locator(".pv-tiles a.tile")
    assert tiles.count() >= 4
    heights = [tiles.nth(i).bounding_box()["height"] for i in range(tiles.count())]
    assert max(heights) <= 120, heights
    # The selected tile still carries its task bar and badge (Ideen 1e).
    sel = page.locator(".pv-tiles a.tile.is-sel")
    assert sel.locator(".tile-segbar").is_visible()
    assert sel.locator(".new-badge").is_visible()
