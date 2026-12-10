"""Wissen v3 (a45, review details) in the browser against the seeded stack:
accent text on the soft accent tint (NEU badge, active-filter tokens, the
skills link) reaches 4.5:1 in both themes, also under the row hover; no text
is cut without a title tooltip (a41 lesson), neighbour chips included; a tap
anywhere on the search pill focuses the field; the active kind facet shows its
number without a box; the context picker has no empty column; titles in the
side lists may wrap below 1024 px; the tablet quick filter stays one row.
"""
from __future__ import annotations

import pytest

CONTRAST_JS = r"""
(sel) => {
  const cv = document.createElement('canvas'); cv.width = 2; cv.height = 1;
  const cx = cv.getContext('2d', {willReadFrequently: true});
  const lin = c => (c /= 255) <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
  const lum = (d, i) => 0.2126 * lin(d[i]) + 0.7152 * lin(d[i + 1]) + 0.0722 * lin(d[i + 2]);
  return [...document.querySelectorAll(sel)].filter(el => el.getClientRects().length).map(el => {
    const chain = [];
    for (let n = el; n; n = n.parentElement) chain.push(getComputedStyle(n).backgroundColor);
    cx.fillStyle = '#ffffff'; cx.fillRect(0, 0, 2, 1);
    for (const c of chain.reverse()) { cx.fillStyle = c; cx.fillRect(0, 0, 2, 1); }
    cx.fillStyle = getComputedStyle(el).color; cx.fillRect(1, 0, 1, 1);
    const d = cx.getImageData(0, 0, 2, 1).data;
    const a = lum(d, 0), b = lum(d, 4);
    const ratio = (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
    return [el.className + ' ' + el.textContent.trim().slice(0, 24), Math.round(ratio * 100) / 100];
  });
}
"""


CUT_JS = r"""
() => [...document.querySelectorAll('main *')].filter(el => {
  if (!el.getClientRects().length) return false;
  const s = getComputedStyle(el);
  const cut = (s.textOverflow === 'ellipsis' && el.scrollWidth > el.clientWidth + 1)
    || (s.webkitLineClamp !== 'none' && el.scrollHeight > el.clientHeight + 2);
  return cut && !el.closest('[title]');
}).map(el => el.className + ': ' + el.textContent.trim().slice(0, 40))
"""


def _open_hits(page, *, limit: int = 4) -> None:
    rows = page.locator("#wx-hits details.wx-hit")
    for i in range(min(limit, rows.count())):
        rows.nth(i).locator("summary").click()
    page.wait_for_function(
        "() => [...document.querySelectorAll('#wx-hits details[open] [data-nb-for]')]"
        ".every(el => el.getAttribute('data-nb-state') === 'done')", timeout=15_000)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_accent_text_on_the_soft_tint_reaches_4_5(open_page, demo_stack, theme):
    page, _watch = open_page(theme=theme)
    ratios = []
    for path in ("/entities", "/entities?q=ADR"):
        page.goto(path, wait_until="networkidle")
        ratios += page.evaluate(CONTRAST_JS, ".wx-new, .wx .fa-token, .wx-skills a")
    page.goto("/entities", wait_until="networkidle")
    page.locator(".wx-srow:has(.wx-new)").first.hover()
    hovered = page.evaluate(CONTRAST_JS, ".wx-srow:hover .wx-new")
    assert hovered and any("wx-new" in label for label, _ in ratios)
    assert [r for r in ratios + hovered if r[1] < 4.5] == []


@pytest.mark.parametrize("width", [390, 1440])
def test_no_text_is_cut_without_a_title(open_page, demo_stack, width):
    page, _watch = open_page(width=width)
    for path in ("/entities", "/entities?q=ADR", "/entities?seit=besuch"):
        page.goto(path, wait_until="networkidle")
        if page.locator("#wx-hits details.wx-hit").count():
            _open_hits(page)
        assert page.evaluate(CUT_JS) == [], path


def test_neighbour_chips_carry_their_title(open_page, demo_stack):
    page, _watch = open_page(width=390)
    page.goto("/entities?q=ADR", wait_until="networkidle")
    _open_hits(page)
    links = page.locator("#wx-hits .nb-chip a")
    assert links.count() > 0
    assert links.evaluate_all(
        "els => els.filter(a => !a.title || a.title !== a.textContent.trim()).length") == 0


@pytest.mark.parametrize("width", [390, 1440])
def test_a_tap_anywhere_on_the_search_pill_focuses_the_field(open_page, demo_stack, width):
    page, _watch = open_page(width=width)
    page.goto("/entities", wait_until="networkidle")
    box = page.locator(".wx-field").bounding_box()
    page.mouse.click(box["x"] + 10, box["y"] + 4)          # padding at the top left
    assert page.evaluate("() => document.activeElement.matches('input.wx-input')")
    page.locator("h1").click()
    page.locator(".wx-ico").click()                        # the magnifier
    assert page.evaluate("() => document.activeElement.matches('input.wx-input')")


def test_active_kind_facet_number_has_no_box(open_page, demo_stack):
    page, _watch = open_page()
    page.goto("/entities?q=ADR&kind=decision", wait_until="networkidle")
    n = page.locator(".wx-fkind.is-active .wx-fn")
    assert n.count() == 1
    assert n.evaluate("el => getComputedStyle(el).backgroundColor") == "rgba(0, 0, 0, 0)"


@pytest.mark.parametrize("width", [390, 1440])
def test_context_picker_has_no_empty_column(open_page, demo_stack, width):
    page, _watch = open_page(width=width)
    page.goto("/entities", wait_until="networkidle")
    page.locator(".wx-quick .sel-btn").click()
    panel = page.locator(".wx-quick .sel-panel")
    assert panel.is_visible()
    assert panel.locator(".sel-rel").count() == 0
    right = panel.bounding_box()["x"] + panel.bounding_box()["width"]
    gaps = [right - c.bounding_box()["x"] - c.bounding_box()["width"]
            for c in panel.locator(".sel-cnt").all()]
    assert gaps and max(gaps) < 32                       # counter at the right edge


def test_side_list_titles_may_wrap_below_1024(open_page, demo_stack):
    page, _watch = open_page(width=390)
    page.goto("/entities", wait_until="networkidle")
    clamps = page.locator(".wx-mini-title").evaluate_all(
        "els => els.map(e => [getComputedStyle(e).whiteSpace, getComputedStyle(e).webkitLineClamp])")
    assert clamps and all(c == ["normal", "2"] for c in clamps)


def test_tablet_quick_filter_is_one_row(open_page, demo_stack):
    page, _watch = open_page(width=800)
    page.goto("/entities", wait_until="networkidle")
    tops = page.locator(".wx-quick .chip, .wx-quick .sel-btn").evaluate_all(
        "els => els.filter(e => e.getClientRects().length)"
        ".map(e => Math.round(e.getBoundingClientRect().top + e.offsetHeight / 2))")
    assert tops and max(tops) - min(tops) <= 4
