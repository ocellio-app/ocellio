"""Wissen v3 (a45, Spec 2026-09-29 §5.2) in the browser against the seeded stack:
the search hit expands and loads its neighbours lazily (feedx.js), Puls
counter 1 and ``/entities?seit=besuch`` show the same number, "Recently
viewed" renders what an entity visit recorded, j/k reach the hit rows,
touch targets of at least 44 px and no sideways scrolling at 390 px, and the
one demo secret shows nowhere — not as a hit, not in a facet, not among the
lazily loaded neighbours of its neighbour.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

import pytest

from e2e_stack import page_problems
from readability import problems, scan

WIDTHS = (390, 1440)
MIN_TAP = 44


def _open_hits(page, *, limit: int = 3) -> int:
    rows = page.locator("#wx-hits details.wx-hit")
    for i in range(min(limit, rows.count())):
        rows.nth(i).locator("summary").click()
    page.wait_for_function(
        "() => [...document.querySelectorAll('#wx-hits details[open] [data-nb-for]')]"
        ".every(el => el.getAttribute('data-nb-state') === 'done')", timeout=15_000)
    return page.locator("#wx-hits details[open] .nb-chip").count()


def _neighbour_title(page, demo_stack) -> str:
    page.goto(f"/entities/{demo_stack.summary.secret_neighbor_id}", wait_until="networkidle")
    return page.locator("h1").first.inner_text().strip()


@pytest.mark.parametrize("width", WIDTHS)
def test_search_hit_expands_with_neighbours(open_page, demo_stack, width):
    page, watch = open_page(width=width)
    page.goto("/entities?q=ADR", wait_until="networkidle")
    assert page.locator("#wx-hits details.wx-hit").count() >= 5
    assert _open_hits(page) >= 1
    opened = page.locator("#wx-hits details.wx-hit[open]").first
    assert opened.locator(".wx-panel").is_visible()
    assert opened.locator("a.wx-open[href^='/entities/']").count() == 1
    for box in opened.locator(".fx-nbs").all():
        assert box.locator(".nb-chip").count() <= 4
    # Relevance bars: descending in relevance order, the first one full.
    widths = [int(re.search(r"w-(\d+)", c).group(1)) for c in
              page.locator(".wx-rfill").evaluate_all("els => els.map(e => e.className)")]
    assert widths[0] == 100 and widths == sorted(widths, reverse=True)
    assert page_problems(page, watch, demo_stack.summary, width=width) == []


def test_counter_one_and_seit_besuch_show_the_same_number(open_page, demo_stack):
    """Transition rule from a41 resolved: counter 1 targets ?seit=besuch, and
    the list there shows exactly as many new entities."""
    page, watch = open_page()
    page.goto("/pulse", wait_until="networkidle")
    card = page.locator(".pv-counters .ctr-created")
    n = int(card.locator(".ctr-n").inner_text().replace(".", ""))
    assert n > 0 and card.get_attribute("href") == "/entities?seit=besuch"
    card.click()
    page.wait_for_load_state("networkidle")
    line = page.locator(".wx-resultline b").first.inner_text()
    assert line.startswith(f"{n} new entr")
    # The list counts the same nodes as the pagination (25 per page).
    shown = page.locator("#wx-hits details.wx-hit").count()
    assert shown == min(n, 25)
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_recently_viewed_renders_the_visit(open_page, demo_stack):
    page, watch = open_page()
    title = _neighbour_title(page, demo_stack)
    page.goto("/entities", wait_until="networkidle")
    seen = page.locator("#wsn-seen")
    assert seen.is_visible()
    rows = seen.locator("a.wsn-hit.wx-mini")
    assert 1 <= rows.count() <= 5
    assert rows.first.locator(".wx-mini-title").inner_text() == title
    assert rows.first.locator(".wx-mini-right").inner_text() == "just now"
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_j_moves_onto_the_hit_rows(open_page, demo_stack):
    page, _watch = open_page()
    page.goto("/entities?q=ADR", wait_until="networkidle")
    page.locator("h1").click()                    # focus out of the search field
    page.keyboard.press("j")
    assert page.evaluate("() => document.activeElement.matches('details.wx-hit > summary')")
    page.keyboard.press("Enter")
    assert page.locator("#wx-hits details.wx-hit").first.get_attribute("open") is not None


def test_j_walks_the_start_rows(open_page, demo_stack):
    """Review RC: j/k on the start view only work because a44's keys.js
    selector (a.wsn-hit) meets a45's rows (a.wsn-hit.wx-srow, .wx-mini) —
    covered so far only by the selector string and the search view."""
    page, _watch = open_page()
    page.goto("/entities", wait_until="networkidle")
    page.locator("h1").click()                    # focus out of the search field
    focused = "() => document.activeElement.matches('a.wsn-hit') && document.activeElement.getAttribute('href')"
    page.keyboard.press("j")
    first = page.evaluate(focused)
    assert first and first.startswith("/entities/")
    page.keyboard.press("j")
    second = page.evaluate(focused)
    assert second and second != first
    page.keyboard.press("k")
    assert page.evaluate(focused) == first
    with page.expect_navigation():
        page.keyboard.press("Enter")
    assert urlsplit(page.url).path == first


def _small_targets(page, selector: str) -> list:
    return page.evaluate(
        """sel => [...document.querySelectorAll(sel)]
             .filter(el => el.getClientRects().length && !el.closest('details:not([open]) > .wx-panel'))
             .map(el => [el.textContent.trim().slice(0, 30), el.getBoundingClientRect().height])
             .filter(([, h]) => h < 43.5)""", selector)


@pytest.mark.parametrize("path, selectors", [
    ("/entities", ".wx-srow, .wx-glink, .wx-gmore, .wx-gmore-projects, .wx-mini, .chip, "
                  ".wx-quick .sel-btn"),
    ("/entities?q=ADR", ".fa-token, .wx-jump, .wx-resultline a, .wx-row, .wx-frow, "
                        ".wx-cpill, .wx-clear, .wx-pager a"),
    ("/entities?seit=besuch", ".fa-token, .wx-jump, .wx-row, .wx-frow, .wx-cpill"),
])
def test_touch_targets_at_390(open_page, demo_stack, path, selectors):
    page, watch = open_page(width=390)
    page.goto(path, wait_until="networkidle")
    if "q=" in path:
        _open_hits(page, limit=2)
        selectors += ", #wx-hits details[open] .wx-foot a"
    assert page.locator(selectors).count() > 0
    assert _small_targets(page, selectors) == []
    assert watch.horizontal_overflow() <= 0
    assert page_problems(page, watch, demo_stack.summary, width=390) == []


@pytest.mark.parametrize("width", WIDTHS)
def test_secret_shows_in_no_wissen_view(open_page, demo_stack, width):
    s = demo_stack.summary
    page, watch = open_page(width=width)
    near = _neighbour_title(page, demo_stack)
    for path in (f"/entities?q={s.secret_title.split()[0]}",
                 f"/entities?projekt={s.secret_project_id}",
                 f"/entities?q={near}",
                 "/entities?seit=besuch", "/entities"):
        page.goto(path, wait_until="networkidle")
        if page.locator("#wx-hits details.wx-hit").count():
            _open_hits(page, limit=6)          # neighbours of the neighbour: ego payloads
        assert page_problems(page, watch, s, width=width) == [], path


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("path", ["/entities", "/entities?q=ADR"])
def test_kind_badges_read_at_12_px_and_contrast(open_page, demo_stack, path, theme):
    """a45 on a44: the knowledge badges came from the removed variant
    "kbadge kb-round" and fell back to the tinted square; now .kb with
    initials ≥ 12 px and white on the darkened kind colour (≥ 4.5:1)."""
    page, watch = open_page(width=1440, theme=theme)
    page.goto(path, wait_until="networkidle")
    rows = scan(page, "main .kb")
    assert len(rows) >= 3
    assert problems(rows) == []
    assert page.locator("main .kbadge.kb-round, main .kb-round").count() == 0
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []
