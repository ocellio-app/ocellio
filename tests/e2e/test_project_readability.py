"""a43, the owner's wish "render tidily and readably": the project page and the
project list at 100 % zoom, 1440 and 390, light and dark.

- Content text in tables and lists ≥ 14 px, secondary text ≥ 13 px, nothing
  readable below 12 px (badges, table head, SVG initials as rendered).
- Every text ≥ 4.5:1 on what it actually sits on, oklab and color-mix fills
  included (readability.py paints them on a canvas instead of skipping them).
- The relation reads as a calm label (sans, 13 px, no capitals), "Who ·
  When" stays on one line at the desktop, and the head keeps the counts apart
  from the last push. The neighbourhood: test_projekt_ego_lesbar.py.
"""
from __future__ import annotations

import pytest

from e2e_stack import page_problems
from readability import problems, scan

# Minimum sizes by region (px); everything else in scope needs 12. The info
# row of the neighbourhood: its hint (own text, no children) and the parts of
# a selected node at 13 — its kind badge, like every badge, at 12.
PD_RULES = [
    (".kx-title", 14), (".fc-text", 14), (".pd-kind li", 14),
    (".pd-meta", 13), (".pd-push", 13), (".pd-stat-sub", 13), (".kx-caption", 13),
    (".kx-rel", 13), (".kx-who", 13), (".kx-panel", 13), (".kx-foot", 13),
    (".pd-feed-sec .fx-rel", 13), (".pd-board", 13), (".ego-info:not(:has(*))", 13),
    (".ego-info-title", 13), (".ego-info-kind", 13), (".ego-info-open", 13),
    (".ego-more", 13), (".ego-legend", 13),
]
PL_RULES = [
    (".pl-title", 14), (".pl-last", 13), (".pl-nums", 13), (".pl-taskline", 13),
    (".pl-open", 13), (".px-legend", 13),
]
CASES = [(w, t) for w in (1440, 390) for t in ("light", "dark")]
IDS = [f"{w}-{t}" for w, t in CASES]


def _project(open_page, demo_stack, width, theme):
    page, watch = open_page(width=width, theme=theme)
    page.goto(f"/projects/{demo_stack.summary.showcase_project_id}", wait_until="networkidle")
    # Every row and panel open: the open explorer rows sit on --raised.
    page.evaluate("() => document.querySelectorAll('main details').forEach(d => { d.open = true; })")
    page.wait_for_selector(".pd-ego .ego-svg .ego-node", state="attached", timeout=10_000)
    page.wait_for_load_state("networkidle")
    return page, watch


@pytest.mark.parametrize(("width", "theme"), CASES, ids=IDS)
def test_project_page_sizes_and_contrast(open_page, demo_stack, width, theme):
    page, watch = _project(open_page, demo_stack, width, theme)
    rows = scan(page, ".pd *", PD_RULES)
    assert len(rows) > 100
    # The neighbourhood is part of the scan: its initials as rendered.
    assert [r for r in rows if r["cls"] == "ego-initial"]
    assert problems(rows) == []
    assert page_problems(page, watch, demo_stack.summary, width=width) == []


@pytest.mark.parametrize(("width", "theme"), CASES, ids=IDS)
def test_project_list_sizes_and_contrast(open_page, demo_stack, width, theme):
    page, watch = open_page(width=width, theme=theme)
    page.goto("/projects", wait_until="networkidle")
    rows = scan(page, ".pl *", PL_RULES)
    assert len(rows) > 30
    assert problems(rows) == []
    assert page_problems(page, watch, demo_stack.summary, width=width) == []


def test_relation_is_a_calm_label_not_mono_capitals(open_page, demo_stack):
    page, _ = _project(open_page, demo_stack, 1440, "light")
    styles = page.locator("#kanten .kx-rel .rel-label").evaluate_all(
        """els => els.filter(e => e.getClientRects().length).map(e => {
             const cs = getComputedStyle(e);
             return [cs.textTransform, cs.fontFamily, parseFloat(cs.fontSize)]; })""")
    assert len(styles) >= 8
    for transform, family, size in styles:
        assert transform != "uppercase"
        assert "mono" not in family.lower() and "menlo" not in family.lower()
        assert size >= 13


def test_who_and_when_share_one_line_on_desktop(open_page, demo_stack):
    page, _ = open_page(width=1440, theme="light")
    page.goto(f"/projects/{demo_stack.summary.showcase_project_id}", wait_until="networkidle")
    tops = page.locator("#kanten .kx-sum .kx-who").evaluate_all(
        """els => els.filter(e => e.getClientRects().length).map(e =>
             [...e.children].map(c => Math.round(c.getBoundingClientRect().top)))""")
    assert len(tops) >= 8
    assert all(len(t) == 2 and t[0] == t[1] for t in tops), tops


@pytest.mark.parametrize("width", [1440, 390])
def test_head_keeps_counts_apart_from_the_last_push(open_page, demo_stack, width):
    page, _ = open_page(width=width, theme="light")
    page.goto(f"/projects/{demo_stack.summary.showcase_project_id}", wait_until="networkidle")
    meta, push = page.locator(".pd-meta"), page.locator(".pd-push")
    assert "entities" in meta.inner_text() and "Push" not in meta.inner_text()
    assert push.inner_text().startswith("Last push")
    assert push.bounding_box()["y"] >= meta.bounding_box()["y"] + meta.bounding_box()["height"]


@pytest.mark.parametrize(("width", "theme"), CASES, ids=IDS)
def test_ego_info_row_after_a_tap_is_readable(open_page, demo_stack, width, theme):
    """Review a43: the scans above only ever saw the hint of the info row. A
    tap fills it with the round kind badge (.kb since a44; before, app.css
    .kbadge at 11 px, kind colour on its own tint, 2.1–5.1:1), title, kind and
    the open link — one node of every kind in the neighbourhood, each scanned."""
    page, watch = _project(open_page, demo_stack, width, theme)
    kinds = page.locator(".pd-ego .ego-node:not(.is-focus)").evaluate_all(
        """els => { const seen = new Map();
             els.forEach((e, i) => { const k = [...e.classList].find(c => c.startsWith('k-'));
               if (k && !seen.has(k)) seen.set(k, i); });
             return [...seen.values()]; }""")
    assert len(kinds) >= 3
    found = []
    for i in kinds:
        page.locator(".pd-ego .ego-node:not(.is-focus)").nth(i).click()
        rows = scan(page, ".pd-ego .ego-info, .pd-ego .ego-info *", PD_RULES)
        assert any(r["cls"].split()[0] == "kb" for r in rows), "no badge after the tap"
        found += problems(rows)
    assert found == []
    assert page_problems(page, watch, demo_stack.summary, width=width) == []


@pytest.mark.parametrize("width", [820, 1024, 1180])
def test_explorer_titles_keep_their_width_beside_the_side_column(open_page, demo_stack, width):
    """Review a43: from 768 px the explorer sits beside the 340 px side column;
    in the desktop grid its titles kept 0–140 px (tablet portrait, half a
    screen). Below 640 px of explorer width the row stacks instead
    (@container kx), above it the grid leaves each title well over 120 px."""
    page, watch = open_page(width=width, theme="light")
    page.goto(f"/projects/{demo_stack.summary.showcase_project_id}", wait_until="networkidle")
    widths = page.locator("#kanten .kx-sum .kx-title").evaluate_all(
        "els => els.filter(e => e.getClientRects().length)"
        ".map(e => e.getBoundingClientRect().width)")
    assert len(widths) >= 8
    assert min(widths) >= 120, sorted(widths)[:4]
    assert page_problems(page, watch, demo_stack.summary, width=width) == []


def test_project_list_never_cuts_the_time_on_phones(open_page, demo_stack):
    """Review a43: on phones "Was zuletzt" flows over up to three lines; the
    time used to sit inline behind the text and vanished in the clamp with a
    long title. The list cuts the text, never the time (a41 lesson)."""
    page, watch = open_page(width=390, theme="light")
    page.goto("/projects", wait_until="networkidle")
    last = page.locator(".pl-last:has(.pl-last-rel)").first
    last.locator(".pl-last-t").evaluate(
        "e => { e.textContent = 'Claude Code updated 3 entities · 5 changes — '"
        " + 'ocellio Handoff 2026-10-08 — Pulse v3 acceptance a43/a44/a45/a47 (owner) '.repeat(3); }")
    last.scroll_into_view_if_needed()
    text = last.locator(".pl-last-t")
    line = text.evaluate("e => parseFloat(getComputedStyle(e).lineHeight)")
    assert text.bounding_box()["height"] <= 3 * line + 1      # clamped to three lines
    shown = last.locator(".pl-last-rel").evaluate(
        """e => { const r = e.getBoundingClientRect();
             const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
             return r.width > 0 && !!hit && (hit === e || e.contains(hit)); }""")
    assert shown, "the time is cut off"
    assert page_problems(page, watch, demo_stack.summary, width=390) == []
