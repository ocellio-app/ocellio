"""Entity page v3 (a44, spec §5.5) in the browser against the demo stack: the
filter pills "Other projects" and "Incoming" switch the connections
(only cross rows with a badge or only incoming ones), 390 px without sideways scrolling in
every filter, touch targets ≥ 44 px (lesson a41: text links too), and at the
secret's neighbour no trace of the secret in any filter.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import asyncpg
import pytest

from e2e_stack import page_problems
from ocellio.web.edge_data import cross_project_edges

MIN_TAP = 44


@pytest.fixture(scope="module")
def cross_entity(demo_stack) -> tuple[str, int]:
    """(Entity, number of its cross connections) with the most cross-project
    edges — since acceptance a44 (q3) provenance
    included, the card shows it in its provenance group. The query
    runs in its own thread: Playwright's sync API already holds an
    event loop here, asyncio.run() would not work in the test thread."""
    async def _pick() -> tuple[str, int]:
        conn = await asyncpg.connect(demo_stack.dsn)
        try:
            rows = await cross_project_edges(conn, limit=None)
        finally:
            await conn.close()
        ends = Counter()
        for r in rows:
            for end in (r["src"], r["dst"]):
                if end["kind"] != "project":        # projects redirect to /projects
                    ends[end["id"]] += 1
        return sorted(ends.items(), key=lambda kv: (-kv[1], kv[0]))[0]
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _pick()).result()


def _rows(page) -> list[dict]:
    return page.evaluate(
        """() => [...document.querySelectorAll('#verbindungen .conn-row')]
             .map(r => ({dir: r.dataset.direction,
                         cross: !!r.querySelector('.xbadge')}))""")


def test_cross_pill_shows_only_cross_rows(open_page, demo_stack, cross_entity):
    entity_id, expected = cross_entity
    page, watch = open_page()
    page.goto(f"/entities/{entity_id}", wait_until="networkidle")
    everything = _rows(page)
    n_cross = sum(r["cross"] for r in everything)
    assert n_cross == expected >= 1
    assert len(everything) > n_cross            # the filter really hides rows
    page.locator(".seg-pill", has_text="Other projects").click()
    page.wait_for_url("**verb=cross**")
    rows = _rows(page)
    assert len(rows) == n_cross and all(r["cross"] for r in rows)
    current = page.locator('.seg-pill[aria-current="true"]')
    assert current.inner_text() == "Other projects"
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_incoming_pill_shows_only_incoming_rows(open_page, demo_stack):
    page, watch = open_page()
    page.goto(f"/entities/{demo_stack.summary.showcase_entity_id}", wait_until="networkidle")
    n_in = sum(r["dir"] == "in" for r in _rows(page))
    assert n_in >= 1
    page.locator(".seg-pill", has_text="Incoming").click()
    page.wait_for_url("**verb=in**")
    rows = _rows(page)
    assert len(rows) == n_in and all(r["dir"] == "in" for r in rows)
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


@pytest.mark.parametrize("verb", ["alle", "cross", "in"])
def test_no_horizontal_scroll_at_390_in_any_filter(open_page, demo_stack, cross_entity,
                                                   verb):
    page, watch = open_page(width=390)
    page.goto(f"/entities/{cross_entity[0]}?verb={verb}", wait_until="networkidle")
    assert watch.horizontal_overflow() <= 0
    assert page_problems(page, watch, demo_stack.summary, width=390) == []


def test_touch_targets_at_390(open_page, demo_stack, cross_entity):
    page, _watch = open_page(width=390)
    page.goto(f"/entities/{cross_entity[0]}", wait_until="networkidle")
    for sel in (".crumb-back", ".pj-tag", ".seg-pill", ".conn-link", ".sheet-trigger",
                ".hist-row", ".share-bar-btn", ".ego-full", ".ego > summary",
                ".doc-meta a", ".ego-node .ego-hit"):
        found = page.evaluate(
            """sel => [...document.querySelectorAll(sel)]
                 .filter(el => el.getClientRects().length)
                 .map(el => {
                   const r = el.getBoundingClientRect();
                   // the invisibly enlarged hit area (::after) counts too
                   const a = getComputedStyle(el, '::after');
                   const grow = a.content !== 'none' ? -2 * parseFloat(a.top || 0) : 0;
                   return [el.textContent.trim().slice(0, 30), r.height + grow];
                 })""", sel)
        assert found, sel
        small = [(t, h) for t, h in found if h < MIN_TAP - 0.5]
        assert small == [], sel


# Everything tappable in main (except running-text links in the markdown, WCAG 2.5.8
# "inline"): the fixed list above missed the version link, toggle and ego nodes.
# Only links in the markdown are exempt — the copy button of a code block
# is not running text and counts too (review a44).
_SCAN_JS = """() => [...document.querySelectorAll(
      'main a, main button, main summary, main input, main select, main [role=button]')]
    .filter(el => !el.closest('dialog') && !(el.matches('a') && el.closest('.markdown-body'))
                  && el.getClientRects().length)
    .filter(el => { const s = getComputedStyle(el);   // from 768 px the ego
                    return s.visibility !== 'hidden'   // summary is only a label
                      && s.display !== 'none' && s.pointerEvents !== 'none'; })
    .map(el => {
      const hit = el.matches('[role=button]') && el.querySelector('.ego-hit');
      const r = (hit || el).getBoundingClientRect();
      const a = getComputedStyle(el, '::after');
      const grow = a.content !== 'none' && a.position === 'absolute'
        ? -2 * parseFloat(a.top || 0) : 0;
      const name = el.className && el.className.baseVal !== undefined
        ? el.className.baseVal : (el.className || el.tagName);
      return [name + ' ' + (el.textContent || el.getAttribute('aria-label') || '')
                .trim().slice(0, 30), r.height + grow];
    })"""


@pytest.mark.parametrize("query", ["", "?verb=cross", "?as_of=2026-09-20"])
def test_every_touch_target_at_390_is_44px(open_page, demo_stack, cross_entity, query):
    page, _watch = open_page(width=390)
    page.goto(f"/entities/{cross_entity[0]}{query}", wait_until="networkidle")
    found = page.evaluate(_SCAN_JS)
    assert len(found) >= 10                        # page really rendered
    small = [(t, round(h, 1)) for t, h in found if h < MIN_TAP - 0.5]
    assert small == []


@pytest.mark.parametrize("width", [800, 1024])
def test_touch_tablet_targets_are_44px(open_page, demo_stack, cross_entity, width):
    """Touch tablet ≥ 768 px (coarse pointer, no hover): the 44 px rules
    applied only up to 767 px — provenance links measured 18 px, date field 32 px."""
    page, _watch = open_page(width=width)
    cdp = page.context.new_cdp_session(page)
    cdp.send("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 5})
    page.goto(f"/entities/{cross_entity[0]}?as_of=2026-09-20", wait_until="networkidle")
    assert page.evaluate("matchMedia('(pointer: coarse)').matches")
    found = page.evaluate(_SCAN_JS)
    assert len(found) >= 10
    small = [(t, round(h, 1)) for t, h in found if h < MIN_TAP - 0.5]
    assert small == []


@pytest.mark.parametrize("width", [390, 800])
def test_history_meta_stays_beside_the_action(open_page, demo_stack, width):
    """Who/when sits to the right of the action; at 768–1023 px and 390 px
    the meta column slid into its own row (rows 80–100 px high)."""
    page, _watch = open_page(width=width)
    page.goto(f"/entities/{demo_stack.summary.showcase_entity_id}", wait_until="networkidle")
    below = page.evaluate("""() => [...document.querySelectorAll('.hist-row')]
        .filter(r => r.querySelector('.hist-meta').getBoundingClientRect().top
                     >= r.querySelector('.hist-main').getBoundingClientRect().bottom - 1)
        .map(r => r.querySelector('.hist-action').textContent)""")
    assert below == []


@pytest.mark.parametrize(("width", "outside", "summary"), [(1440, True, False),
                                                            (390, False, True)])
def test_neighbourhood_label_sits_above_the_card_like_provenance(
        open_page, demo_stack, width, outside, summary):
    """From 768 px "Neighborhood" stands like "Provenance" as a section label above
    the card (the summary is inactive there); on a phone the summary stays the
    visible toggle in the card."""
    page, _watch = open_page(width=width)
    page.goto(f"/entities/{demo_stack.summary.showcase_entity_id}", wait_until="networkidle")
    label = page.locator(".ed-side .sec-label", has_text="Neighborhood")
    assert label.count() == 1 and label.is_visible() is outside
    box = page.locator(".ed-ego .ego > summary").bounding_box()
    assert (box is not None and box["height"] >= 20) is summary
    if outside:
        # Review RC: as h2 the labels inherited Sora, everywhere else it is Hanken.
        fonts = page.locator(".ed-side .sec-label").evaluate_all(
            "els => els.map(e => getComputedStyle(e).fontFamily)")
        assert fonts and all(f.startswith('"Hanken Grotesk"') for f in fonts), fonts


# Provenance: the dot belongs to the row it marks — its centre lies
# at the height of the verb (the first element of each row), no matter whether the row
# carries a 44 px link ("this" does not) or the title wraps.
_TRAIL_JS = """() => [...document.querySelectorAll('.trail-row')].map(row => {
    const verb = row.querySelector('.trail-verb').getBoundingClientRect();
    const own = getComputedStyle(row, '::before');
    const onRow = own.content !== 'none' && own.display !== 'none';
    const host = onRow ? row.getBoundingClientRect() : verb;
    const b = onRow ? own : getComputedStyle(row.querySelector('.trail-verb'), '::before');
    const dot = host.top + parseFloat(b.top) + parseFloat(b.height) / 2;
    return [row.textContent.trim().slice(0, 40), +(dot - (verb.top + verb.height / 2)).toFixed(1)];
  })"""


@pytest.mark.parametrize("width", [390, 1440])
def test_trail_dot_sits_on_its_verb(open_page, demo_stack, width):
    page, _watch = open_page(width=width)
    page.goto(f"/entities/{demo_stack.summary.showcase_entity_id}", wait_until="networkidle")
    rows = page.evaluate(_TRAIL_JS)
    assert len(rows) >= 3
    assert [(t, d) for t, d in rows if abs(d) > 2] == []


# Neighborhood readable (a41 lesson: text 4.5:1, graphics 3:1, both themes):
# initial against the node surface, ring against the card; the surface is
# opaque so that no edge runs through the letter.
_EGO_JS = """() => {
  const cv = document.createElement('canvas'); cv.width = cv.height = 1;
  const cx = cv.getContext('2d', {willReadFrequently: true});
  const rgba = s => { cx.clearRect(0, 0, 1, 1); cx.fillStyle = 'rgba(0,0,0,0)';
    cx.fillStyle = s; cx.fillRect(0, 0, 1, 1); const d = cx.getImageData(0, 0, 1, 1).data;
    return [d[0], d[1], d[2], d[3] / 255]; };
  const over = (t, b) => [0, 1, 2].map(i => t[i] * t[3] + b[i] * (1 - t[3]));
  const lum = c => { const f = v => { v /= 255;
      return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
    return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2]); };
  const ratio = (a, b) => { const x = lum(a), y = lum(b);
    return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05); };
  const card = rgba(getComputedStyle(document.querySelector('.ed-ego')).backgroundColor);
  return [...document.querySelectorAll('.ego-node')].map(g => {
    const d = getComputedStyle(g.querySelector('.ego-disc'));
    const fill = rgba(d.fill), disc = over(fill, card);
    const ink = over(rgba(getComputedStyle(g.querySelector('.ego-initial')).fill), disc);
    const ring = over(rgba(d.stroke), card);
    return {node: g.getAttribute('class'), opaque: fill[3] > 0.99,
            text: ratio(ink, disc), ring: ratio(ring, card)};   // ungerundet (WCAG)
  });
}"""


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_ego_nodes_are_legible(open_page, demo_stack, theme):
    page, _watch = open_page(width=1440, theme=theme)
    page.goto(f"/entities/{demo_stack.summary.showcase_entity_id}", wait_until="networkidle")
    nodes = page.evaluate(_EGO_JS)
    assert len(nodes) >= 3
    bad = [n for n in nodes if not n["opaque"] or n["text"] < 4.5 or n["ring"] < 3]
    assert bad == []


def test_ego_uses_the_card_when_the_outer_ring_is_hidden(open_page, demo_stack):
    """Without an outer ring (too many nodes) the graph used only two thirds
    of the area; the inner ring then moves outwards (viewBox 360)."""
    page, _watch = open_page(width=1440)
    page.goto(f"/entities/{demo_stack.summary.showcase_entity_id}", wait_until="networkidle")
    # Ring 2 hidden: no node on radius 150 — and since the acceptance
    # no "+n" for it (only hidden direct neighbours count).
    radii = page.evaluate("""() => [...document.querySelectorAll('.ego-node:not(.is-focus)')]
      .map(g => { const m = g.getAttribute('transform').match(/translate\\(([-\\d.]+),([-\\d.]+)\\)/);
                  return Math.hypot(m[1] - 180, m[2] - 180); })""")
    assert radii and all(abs(r - 150) > 1 for r in radii)
    assert page.locator(".ego-more-link").count() == 0
    box = page.evaluate("() => { const b = document.querySelector('.ego-svg').getBBox();"
                        " return [b.width, b.height]; }")
    assert min(box) >= 300


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_round_kind_badge_of_an_emergent_kind_stays_legible(open_page, demo_stack, theme):
    """The round kind badge is since the acceptance solely .kb (explorer.css): a
    new kind without a k-<slug> colour falls back to --faint there and must hold
    4.5:1 with white lettering in both themes."""
    page, _watch = open_page(width=1440, theme=theme)
    page.goto(f"/entities/{demo_stack.summary.showcase_entity_id}", wait_until="networkidle")
    ratios = page.evaluate("""() => {
      const cv = document.createElement('canvas'); cv.width = cv.height = 1;
      const cx = cv.getContext('2d', {willReadFrequently: true});
      const rgb = s => { cx.clearRect(0, 0, 1, 1); cx.fillStyle = s; cx.fillRect(0, 0, 1, 1);
        return [...cx.getImageData(0, 0, 1, 1).data].slice(0, 3); };
      const lum = c => { const f = v => { v /= 255;
          return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
        return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2]); };
      return ['k-widget', 'k-concept'].map(k => {
        const el = document.createElement('span');
        el.className = 'kb ' + k; el.textContent = 'W';
        document.querySelector('.ed-article').appendChild(el);
        const s = getComputedStyle(el);
        const bg = lum(rgb(s.backgroundColor)), fg = lum(rgb(s.webkitTextFillColor));
        el.remove();
        return (Math.max(bg, fg) + 0.05) / (Math.min(bg, fg) + 0.05);
      });
    }""")
    assert min(ratios) >= 4.5, ratios


@pytest.mark.parametrize("verb", ["alle", "cross", "in"])
def test_secret_neighbour_leaks_nothing_in_any_filter(open_page, demo_stack, verb):
    s = demo_stack.summary
    page, watch = open_page(width=390)
    resp = page.goto(f"/entities/{s.secret_neighbor_id}?verb={verb}", wait_until="networkidle")
    assert resp is not None and resp.status == 200
    assert page_problems(page, watch, s, width=390) == []
