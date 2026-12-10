"""Projekte v3 at 390 px — the review a43 findings as browser checks: the
"weitere laden" link keeps the whole list open (it targets #kanten-alle, the
:target of the ten-row rule), and every link and summary on both project
pages is a 44 px touch target (text links included, a41 lesson), and project
titles in the list wrap instead of ending in an ellipsis (a41 lesson: no
clamp that swallows the title — "Edge gateway" and "Edge gateway ·
TLS-Rotation" differ only in the clipped part). Explorer rows keep their
columns: the relation column has one width, so "Nach" starts at the same x
in every row (a revoked row pushed it right), and titles wrap there too.
"""
from __future__ import annotations

import pytest

from e2e_stack import page_problems
from ocellio.web.project_page import edges_href

ROWS = "#kanten details.kx-row"


def _visible_rows(page) -> int:
    return page.locator(ROWS).evaluate_all(
        "els => els.filter(e => e.getClientRects().length).length")


def _all_rows(page) -> None:
    """Show every rendered row (the phone starts with ten)."""
    more = page.locator(".kx-mobile-more a")
    if more.count() and more.is_visible():
        more.click()
    total = page.locator(ROWS).count()
    page.wait_for_function(
        "n => [...document.querySelectorAll('#kanten details.kx-row')]"
        ".filter(e => e.getClientRects().length).length === n", arg=total)


def test_load_more_link_keeps_the_list_open_on_the_phone(open_page, demo_stack):
    pid = demo_stack.summary.showcase_project_id
    page, watch = open_page(width=390)
    # The link "load 50 more" / "load all" as the page builds it.
    page.goto(edges_href(pid, mode="alle", n=100), wait_until="networkidle")
    rendered = page.locator(ROWS).count()
    assert rendered > 10
    assert _visible_rows(page) == rendered
    assert page.locator(".kx-mobile-more").evaluate("el => el.getClientRects().length") == 0
    assert page_problems(page, watch, demo_stack.summary, width=390) == []


_SMALL_TARGETS = """() => [...document.querySelectorAll('main a, main summary')]
  .filter(el => el.getClientRects().length)
  .map(el => [el.className || el.tagName, (el.textContent || '').trim().slice(0, 40),
              Math.round(el.getBoundingClientRect().height)])
  .filter(x => x[2] < 44)"""


@pytest.mark.parametrize("path", ["detail", "detail-open", "list"])
def test_every_link_is_a_touch_target_on_the_phone(open_page, demo_stack, path):
    s = demo_stack.summary
    page, watch = open_page(width=390)
    page.goto("/projects" if path == "list" else f"/projects/{s.showcase_project_id}",
              wait_until="networkidle")
    if path == "detail-open":
        _all_rows(page)
        page.locator(f"{ROWS} > summary").first.click()
        if page.locator(".pd-desc > summary").count():
            page.locator(".pd-desc > summary").click()
    assert page.evaluate(_SMALL_TARGETS) == []
    assert page_problems(page, watch, s, width=390) == []


_CLIPPED = """sel => [...document.querySelectorAll(sel)]
  .filter(el => el.getClientRects().length && el.scrollWidth > el.clientWidth + 1)
  .map(el => el.textContent.trim())"""


def test_project_titles_wrap_on_the_phone(open_page, demo_stack):
    page, watch = open_page(width=390)
    page.goto("/projects", wait_until="networkidle")
    assert page.locator(".pl-title").count() >= 3
    assert page.evaluate(_CLIPPED, ".pl-title") == []
    assert page_problems(page, watch, demo_stack.summary, width=390) == []


def test_explorer_rows_keep_their_columns_on_the_phone(open_page, demo_stack):
    page, watch = open_page(width=390)
    page.goto(f"/projects/{demo_stack.summary.showcase_project_id}", wait_until="networkidle")
    _all_rows(page)
    assert page.locator(f"{ROWS}.is-invalid").count() >= 1
    assert page.evaluate(_CLIPPED, "#kanten .kx-title") == []
    starts = page.evaluate(
        """() => [...document.querySelectorAll('#kanten details.kx-row')]
             .map(r => Math.round(r.querySelector('.kx-dst').getBoundingClientRect().left))""")
    assert len(starts) >= 2 and len(set(starts)) == 1, starts
    assert page_problems(page, watch, demo_stack.summary, width=390) == []
