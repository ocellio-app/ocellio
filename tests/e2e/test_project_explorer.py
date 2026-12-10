"""Projects v3 (a43) in the browser: the edge explorer of the project page —
filter pills switch the rows, a row expands to event/source/validity/reason,
revoked edges stay grey under "All" only, the phone shows ten rows first —
plus the ego marks (new nodes, edges into other projects), the project list in
the order of the pulse tiles and the secret project under every filter.
"""
from __future__ import annotations

import re

import pytest

from e2e_stack import page_problems

WIDTHS = (390, 1440)
MIN_TAP = 44
ROWS = "#kanten details.kx-row"


def _project(page, demo_stack, query: str = "") -> None:
    page.goto(f"/projects/{demo_stack.summary.showcase_project_id}{query}",
              wait_until="networkidle")


@pytest.mark.parametrize("width", WIDTHS)
def test_filter_pills_switch_the_rows(open_page, demo_stack, width):
    page, watch = open_page(width=width)
    _project(page, demo_stack)
    everything = page.locator(ROWS).count()
    assert everything >= 2
    page.locator(".kx-pill", has_text="Between projects").click()
    page.wait_for_url(re.compile(r"[?&]kanten=cross"))
    rows = page.locator(ROWS)
    assert 1 <= rows.count() < everything
    assert rows.evaluate_all("els => els.every(e => e.classList.contains('is-cross'))")
    assert page.locator(".kx-pill.is-active").inner_text() == "Between projects"
    # Every cross row names the other project in a badge under one of its ends.
    assert page.locator(f"{ROWS} .xbadge").count() == rows.count()
    assert page_problems(page, watch, demo_stack.summary, width=width) == []


@pytest.mark.parametrize("width", WIDTHS)
def test_row_expands_to_its_provenance(open_page, demo_stack, width):
    page, watch = open_page(width=width)
    _project(page, demo_stack)
    row = page.locator(ROWS).first
    row.locator("summary").click()
    panel = row.locator(".kx-panel")
    assert panel.is_visible()
    text = panel.inner_text()
    for label in ("Event", "Source", "Valid", "Reason"):
        assert label in text
    assert re.search(r"edge_created · seq \d+", text)
    assert panel.locator("a.kx-act").count() >= 3
    as_of = panel.locator("a.kx-act", has_text="State at this point").get_attribute("href")
    assert as_of.startswith("/graph?as_of=") and "&focus=" in as_of
    if width == 390:
        for el in panel.locator("a.kx-act").all() + page.locator(".kx-pill").all():
            assert el.bounding_box()["height"] >= MIN_TAP - 0.5
    assert page_problems(page, watch, demo_stack.summary, width=width) == []


def test_revoked_edges_are_grey_and_only_under_alle(open_page, demo_stack):
    page, watch = open_page()
    _project(page, demo_stack)
    revoked = page.locator(f"{ROWS}.is-invalid")
    assert revoked.count() >= 1
    colors = page.evaluate(
        """() => [...document.querySelectorAll('#kanten details.kx-row > summary')]
             .map(s => [s.parentElement.classList.contains('is-invalid'),
                        getComputedStyle(s).color])""")
    grey = {c for invalid, c in colors if invalid}
    normal = {c for invalid, c in colors if not invalid}
    assert grey and normal and grey.isdisjoint(normal)
    first = revoked.first
    assert "(revoked)" in first.locator("summary").inner_text() or \
        "(removed)" in first.locator("summary").inner_text()
    first.locator("summary").click()
    reason = first.locator(".kx-panel").inner_text()
    assert re.search(r"undone|revoked|removed in a merge", reason)
    for mode in ("cross", "neu", "curator"):
        _project(page, demo_stack, f"?kanten={mode}")
        assert page.locator(f"{ROWS}.is-invalid").count() == 0, mode
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_phone_shows_ten_rows_then_the_rest(open_page, demo_stack):
    page, watch = open_page(width=390)
    _project(page, demo_stack)
    rows = page.locator(ROWS)
    total = rows.count()
    assert total > 10
    visible = rows.evaluate_all("els => els.filter(e => e.getClientRects().length).length")
    assert visible == 10
    more = page.locator(".kx-mobile-more a")
    assert more.inner_text() == f"show {total - 10} more edges"
    assert more.bounding_box()["height"] >= MIN_TAP - 0.5
    more.click()
    page.wait_for_function(
        "n => [...document.querySelectorAll('#kanten details.kx-row')]"
        ".filter(e => e.getClientRects().length).length === n", arg=total)
    assert watch.horizontal_overflow() <= 0
    assert page_problems(page, watch, demo_stack.summary, width=390) == []


def test_ego_marks_new_nodes_and_edges_into_other_projects(open_page, demo_stack):
    page, watch = open_page()
    _project(page, demo_stack)
    page.wait_for_selector(".ego-svg .ego-node", timeout=10_000)
    assert page.locator(".ego[data-ego-marks='1'] .ego-node.is-new").count() >= 1
    cross = page.locator(".ego-svg line.ego-edge.is-cross")
    assert cross.count() >= 1
    assert re.search(r"\bpjb-[0-4]\b", cross.first.get_attribute("class"))
    assert page.locator(".ego-legend").inner_text().startswith("purple = new since you")
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_project_list_follows_the_pulse_tiles(open_page, demo_stack):
    page, watch = open_page()
    page.goto("/pulse", wait_until="networkidle")
    tiles = page.locator(".pv-tiles a.tile:not(.tile-orphan) .tile-title").all_inner_texts()
    page.goto("/projects", wait_until="networkidle")
    rows = page.locator(".pl-row:not(.pl-orphan) .pl-title").all_inner_texts()
    assert tiles and rows[:len(tiles)] == tiles
    assert page.locator(".pl-row").last.get_attribute("class").endswith("pl-orphan")
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_times_follow_berlin_days_not_24h_blocks(open_page, demo_stack):
    """Review RC: the list, the pulse tiles and "Between projects" said "1 d ago …
    12 d ago" while Knowledge, entity, explorer and the feed said "yesterday"/"27 Nov"."""
    page, watch = open_page()
    for path in ("/projects", "/pulse"):
        page.goto(path, wait_until="networkidle")
        text = page.locator("main").inner_text()
        assert not re.search(r"\b\d+ d ago", text), path
        assert "yesterday" in text, path                   # the seed moves every day
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


@pytest.mark.parametrize("mode", ["alle", "cross", "neu", "curator"])
def test_secret_project_under_every_filter(open_page, demo_stack, mode):
    s = demo_stack.summary
    page, watch = open_page(width=390)
    resp = page.goto(f"/projects/{s.secret_project_id}?kanten={mode}", wait_until="networkidle")
    assert resp is not None and resp.status == 200
    for row in page.locator(ROWS).all()[:10]:
        row.locator("summary").click()
    assert page_problems(page, watch, s, width=390) == []
