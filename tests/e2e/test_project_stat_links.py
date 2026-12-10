"""Acceptance a43, question 2 (owner 2026-10-08): the four stat cards of the
project page are links like the pulse counters — the whole card is the
target, at least 44 px high on the phone, with a visible keyboard focus.
"New since you" jumps to the history on the same page, where exactly the
counted rows carry the new dot (addendum 06ac8ffb, 2026-10-09).
"""
from __future__ import annotations

import re

import pytest

from e2e_stack import page_problems

CARDS = ".pd-stats a.pd-stat"


@pytest.mark.parametrize("width", [390, 1440])
def test_cards_are_whole_links_with_touch_size(open_page, demo_stack, width):
    page, watch = open_page(width=width)
    pid = demo_stack.summary.showcase_project_id
    page.goto(f"/projects/{pid}", wait_until="networkidle")
    cards = page.locator(CARDS)
    hrefs = cards.evaluate_all("els => els.map(e => e.getAttribute('href'))")
    assert "#verlauf" in hrefs
    assert f"/projects/{pid}?kanten=cross#kanten" in hrefs
    for card in cards.all():
        box = card.bounding_box()
        assert box["height"] >= 44 and box["width"] >= 44
    assert page_problems(page, watch, demo_stack.summary, width=width) == []


def test_cross_card_opens_the_cross_filter(open_page, demo_stack):
    page, watch = open_page(width=1440)
    pid = demo_stack.summary.showcase_project_id
    page.goto(f"/projects/{pid}", wait_until="networkidle")
    card = page.locator(CARDS, has_text="Links to other projects")
    n = card.locator(".pd-stat-n").inner_text()
    card.click()
    page.wait_for_url(re.compile(r"\?kanten=cross#kanten$"))
    assert page.locator(".kx-pill.is-active").inner_text() == "Between projects"
    # The number on the card is the number of rows under the filter.
    assert page.locator(".kx-card > .kx-foot:last-of-type").inner_text().startswith(f"{n} ")
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


@pytest.mark.parametrize("width", [390, 1440])
def test_new_card_jumps_to_its_rows_in_the_verlauf(open_page, demo_stack, width):
    """The number on "New since you" counts history rows since the marker; the
    jump lands on them below the sticky top nav, same marker, no pulse visit in
    between. The demo project has more new rows than the compact history shows
    (8) — that card and dots count exactly the same rows is the page contract in
    tests/web/test_project_stat_links.py."""
    page, watch = open_page(width=width)
    page.goto(f"/projects/{demo_stack.summary.showcase_project_id}", wait_until="networkidle")
    card = page.locator(CARDS, has_text="New since you")
    n = int(card.locator(".pd-stat-n").inner_text())
    assert n > 0
    card.click()
    page.wait_for_url(re.compile(r"#verlauf$"))
    section = page.locator("#verlauf")
    assert section.evaluate(
        "e => { const r = e.getBoundingClientRect(),"
        " nav = document.querySelector('.topnav').getBoundingClientRect();"
        " return r.top >= nav.bottom - 1 && r.top < innerHeight; }")
    assert section.locator(".fc-row .new-dot").count() == min(n, 8)
    assert page_problems(page, watch, demo_stack.summary, width=width) == []


def test_keyboard_focus_on_a_card_is_visible(open_page, demo_stack):
    page, _ = open_page(width=1440)
    page.goto(f"/projects/{demo_stack.summary.showcase_project_id}", wait_until="networkidle")
    page.locator(".pd-crumb a").focus()
    for _ in range(40):
        page.keyboard.press("Tab")
        if page.evaluate("() => document.activeElement.matches('a.pd-stat')"):
            break
    style = page.evaluate("() => { const s = getComputedStyle(document.activeElement);"
                          " return [s.outlineStyle, parseFloat(s.outlineWidth)]; }")
    assert style[0] != "none" and style[1] >= 2


def test_triage_filter_links_are_touch_targets(open_page, demo_stack):
    """Review a43: the hint above the triage filtered by a project
    (/proposals?projekt=, target of the "Entscheidungen" card) has two text
    links in a sentence — on the phone each one is a 44 px target."""
    page, watch = open_page(width=390)
    page.goto(f"/proposals?projekt={demo_stack.summary.showcase_project_id}",
              wait_until="networkidle")
    links = page.locator(".tri-filter a")
    assert links.count() == 2
    for link in links.all():
        assert link.bounding_box()["height"] >= 44
    assert page_problems(page, watch, demo_stack.summary, width=390) == []
