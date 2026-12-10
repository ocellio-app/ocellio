"""Entity page "tidy and readable" (acceptance a44, ADR 06ac77fd; owner: "please
make sure you render this tidily and readably"). Yardstick at 100 %
zoom, 1440 and 390 px, light and dark:

- Content (body, connection titles, provenance titles, history, attribute values)
  ≥ 14 px, secondary text ≥ 13 px, badges and table head ≥ 12 px, nothing
  readable below that;
- Contrast ≥ 4.5:1 — also on oklab/color-mix surfaces, unrounded; kind
  badges (aria-hidden) and the SVG initials in the ego count too, as rendered
  (readability.py, the same scan as on the project page);
- Relations not as grey mono capitals but as a calm pill in sans;
- the long, structured body of the hub decision (demo seed) renders
  headings, table, lists, quote, code and link; on a phone the table scrolls
  in itself instead of letting the page scroll sideways.
"""
from __future__ import annotations

import pytest

from e2e_stack import page_problems
from readability import problems, scan

# The last matching rule wins (scan(..., last_wins=True)): first the page
# default, then content, then the exceptions down to 12 px.
RULES = [
    (".ed-page", 13),
    (".doc-body, .conn-title, .trail-row > a, .trail-this, .hist-action, .attr-val", 14),
    (".copy-btn", 13),
    (".xbadge, .new-tag, .kind-pill, .ctx-badge, .status-badge, .pj-tag, .hist-v, "
     ".secret-flag, .doc-body th, .kb, .ego-initial", 12),
]


def _open(open_page, demo_stack, width: int, theme: str):
    page, watch = open_page(width=width, theme=theme)
    page.goto(f"/entities/{demo_stack.summary.showcase_entity_id}", wait_until="networkidle")
    page.wait_for_selector(".ego-svg .ego-node", timeout=10_000)
    page.evaluate("() => document.querySelectorAll('.ed-page details').forEach(d => { d.open = true; })")
    return page, watch


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1440, 390])
def test_entity_page_text_is_large_enough_and_contrasted(open_page, demo_stack, width, theme):
    page, watch = _open(open_page, demo_stack, width, theme)
    # The info row of the ego graph counts too: select the project neighbour
    # (its kind badge was the tinted square, dark 2.6:1).
    page.locator(".ego-svg g.ego-node.k-project:not(.is-focus)").first.click()
    assert page.locator(".ed-ego .ego-info-title").count() == 1
    rows = scan(page, ".ed-page *", RULES, last_wins=True)
    assert [r for r in rows if r["cls"] == "ego-initial"]        # SVG counts too
    assert problems(rows) == []
    assert page_problems(page, watch, demo_stack.summary, width=width) == []


def test_relations_read_as_calm_sans_pills(open_page, demo_stack):
    page, _watch = _open(open_page, demo_stack, 1440, "light")
    styles = page.evaluate("""() => [...document.querySelectorAll('.conn-group-h .rel-raw')]
      .map(el => { const s = getComputedStyle(el);
        return [el.textContent, s.fontFamily, s.textTransform, parseFloat(s.fontSize),
                s.borderRadius]; })""")
    assert len(styles) >= 2
    for text, family, transform, size, radius in styles:
        assert "mono" not in family.lower() and "Hanken" in family, (text, family)
        assert transform == "none" and size >= 13 and radius != "0px", text
    # Headings, fold groups, page labels and provenance verbs in
    # sentence case, not in capitals ("Mentioned in" is not in the showcase).
    for sel, required in ((".doc-h", True), (".ed-side .sec-label", True),
                          ("details.conn-fold > summary", True), (".trail-verb", True),
                          ("details.backlinks > summary", False)):
        tt = page.evaluate("s => [...document.querySelectorAll(s)].map(e => "
                           "getComputedStyle(e).textTransform)", sel)
        assert (bool(tt) or not required) and set(tt) <= {"none"}, sel


def test_structured_body_renders_every_block(open_page, demo_stack):
    page, _watch = _open(open_page, demo_stack, 1440, "light")
    body = page.locator(".doc-body")
    for sel, n in (("h2", 3), ("h3", 1), ("table th", 4), ("ol > li", 3), ("ul ul > li", 1),
                   ("blockquote", 1), ("pre code", 1), ("a[href^='https://']", 1)):
        assert body.locator(sel).count() >= n, sel
    # Paragraphs and headings have room: spacing above an h2 ≥ 24 px,
    # line height of body text ≥ 1.6.
    gap, lh = page.evaluate("""() => { const h = document.querySelector('.doc-body h2:not(:first-child)');
      const p = document.querySelector('.doc-body p'); const s = getComputedStyle(p);
      return [parseFloat(getComputedStyle(h).marginTop),
              parseFloat(s.lineHeight) / parseFloat(s.fontSize)]; }""")
    assert gap >= 24 and lh >= 1.6


def test_body_table_scrolls_inside_at_390(open_page, demo_stack):
    page, watch = _open(open_page, demo_stack, 390, "light")
    box = page.evaluate("""() => { const t = document.querySelector('.doc-body table');
      const b = document.querySelector('.doc-body').getBoundingClientRect(), r = t.getBoundingClientRect();
      return {right: r.right, bodyRight: b.right, scroll: t.scrollWidth > t.clientWidth,
              overflow: getComputedStyle(t).overflowX}; }""")
    assert box["right"] <= box["bodyRight"] + 0.5
    assert box["overflow"] == "auto"
    assert page_problems(page, watch, demo_stack.summary, width=390) == []


# Probes for cases the demo body does not contain: a diff line and code in
# a table (DOM APIs instead of innerHTML, like the app code under the CSP).
_PROBES = """() => {
  const body = document.querySelector('.doc-body');
  const el = (tag, cls, text) => { const e = document.createElement(tag);
    if (cls) e.className = cls; if (text) e.textContent = text; return e; };
  const pre = el('pre', 'highlight'), code = el('code');
  code.appendChild(el('span', 'gi', '+ Fenster 14 Tage')); pre.appendChild(code);
  const table = el('table'), head = el('tr'), row = el('tr');
  const th = el('th'), td = el('td');
  th.appendChild(el('code', '', 'env')); td.appendChild(el('code', '', 'PULS_WINDOW_DAYS'));
  head.appendChild(th); row.appendChild(td);
  table.appendChild(el('thead')).appendChild(head); table.appendChild(el('tbody')).appendChild(row);
  body.append(pre, table);
}"""


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_diff_lines_and_code_in_tables_stay_readable(open_page, demo_stack, theme):
    """Review a44: the darkened diff green (.gi) had no override in the
    dark theme (2.4:1), and code in tables at .92em fell below 14 or 12 px
    of the smaller table font."""
    page, _watch = _open(open_page, demo_stack, 1440, theme)
    page.evaluate(_PROBES)
    rows = scan(page, ".doc-body pre .gi, .doc-body td code, .doc-body th code",
                [(".doc-body td", 14), (".doc-body th", 12)])
    assert len(rows) == 3
    assert problems(rows) == []


def test_origin_links_keep_their_touch_areas_apart(open_page, demo_stack):
    """Review a44: on a phone the origin links carry their 44 px as padding around
    a 21 px line; without line spacing the hit areas overlapped, a
    tap on the last line of a link opened the next one."""
    page, watch = _open(open_page, demo_stack, 390, "light")
    found = page.evaluate("""() => {
      const row = document.createElement('div'); row.className = 'origin-row';
      ['ersetzt durch', 'abgeleitet von', 'ersetzt'].forEach((verb, i) => {
        const span = document.createElement('span'), a = document.createElement('a');
        a.href = '#'; a.textContent = 'Recherche ' + i + ' zum Datenfenster des Pulses mit Messungen';
        span.append(verb + ' ', a); row.appendChild(span); });
      document.querySelector('.doc-meta').after(row);
      const rects = [...row.querySelectorAll('a')].map(a => [...a.getClientRects()]);
      let overlaps = 0;
      for (let i = 0; i < rects.length; i++) for (let j = i + 1; j < rects.length; j++)
        for (const r of rects[i]) for (const s of rects[j])
          if (Math.min(r.right, s.right) - Math.max(r.left, s.left) > 0.5
              && Math.min(r.bottom, s.bottom) - Math.max(r.top, s.top) > 0.5) overlaps++;
      return [rects.length, Math.min(...rects.flat().map(r => r.height)), overlaps];
    }""")
    links, min_height, overlaps = found
    assert links == 3 and min_height >= 44 - 0.5 and overlaps == 0
    assert page_problems(page, watch, demo_stack.summary, width=390) == []


def test_copy_button_is_a_visible_touch_target(open_page, demo_stack):
    """Review a44: the copy button of the code blocks was 25.6 px high on a phone and
    invisible until the (missing) hover; "Copied" was light at 4.22:1."""
    page, watch = _open(open_page, demo_stack, 390, "light")
    btn = page.locator(".doc-body pre .copy-btn").first
    box = btn.bounding_box()
    assert box["height"] >= 44
    assert btn.evaluate("e => getComputedStyle(e).opacity") == "1"
    code = page.locator(".doc-body pre code").first.bounding_box()
    assert code["y"] >= box["y"] + box["height"] - 1          # Code beginnt darunter
    btn.evaluate("e => e.classList.add('copied')")
    assert problems(scan(page, ".doc-body pre .copy-btn")) == []
    assert page_problems(page, watch, demo_stack.summary, width=390) == []


def test_secret_flag_reads_at_45_to_1_in_light(open_page, demo_stack):
    """Review a44: the secret flag (--danger, 13 px on white) was at 4.35:1.
    The admin may open the page of the secret (body redacted)."""
    page, _watch = open_page(width=1440, theme="light")
    page.goto(f"/entities/{demo_stack.summary.secret_id}", wait_until="networkidle")
    rows = scan(page, ".secret-flag")
    assert rows and problems(rows) == []
