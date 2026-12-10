"""Review RC: link text and the active tab keep 4.5:1 in the dark theme on
every page, not only in the explorer rows (Spec §6). --accent (#a05cff) read
3.95:1 on --panel and 3.34:1 on --raised as text; text links and active tabs
now use --link (tokens.css), surfaces keep --accent.

The scan looks at every element with its own text against the background it
sits on: translucent fills (active tab, accent tint) are mixed onto the first
opaque one, -webkit-text-fill-color wins over color. Large text (24 px, or
18.66 px bold) and a lone symbol (▾ ● ◉ ▦) need 3:1 (WCAG 1.4.3 / 1.4.11).
Elements on a gradient or an oklab fill are skipped — the badges carry their
own checks — and so is the project dot next to a project name (a colour code
with its text beside it, Spec §6). Every <details> in main is open: the panel
links sit on --raised.
"""
from __future__ import annotations

import pytest

from e2e_stack import page_problems

PAGES = {
    "puls": "/pulse",
    "projekte": "/projects",
    "projekt": "/projects/{project}",
    "entitaet": "/entities/{entity}",
    "wissen": "/entities",
    "search_knowledge": "/entities?q=ADR",
    "graph": "/graph",
}

LOW_CONTRAST = r"""sel => {
  function parse(c) {
    let m = c.match(/rgba?\(([^)]+)\)/);
    if (m) { const p = m[1].split(',').map(parseFloat);
      return {r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1}; }
    m = c.match(/color\(srgb ([\d.e-]+) ([\d.e-]+) ([\d.e-]+)(?: \/ ([\d.e-]+))?\)/);
    if (m) return {r: 255 * m[1], g: 255 * m[2], b: 255 * m[3], a: m[4] ? +m[4] : 1};
    return null; }
  function over(top, base) { const a = top.a;
    return {r: top.r * a + base.r * (1 - a), g: top.g * a + base.g * (1 - a),
            b: top.b * a + base.b * (1 - a), a: 1}; }
  function lum(c) { const f = v => { v /= 255;
      return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
    return 0.2126 * f(c.r) + 0.7152 * f(c.g) + 0.0722 * f(c.b); }
  function bg(el) {
    const layers = [];
    for (let e = el; e; e = e.parentElement) {
      const cs = getComputedStyle(e);
      if (cs.backgroundImage !== 'none' && e !== document.body
          && e !== document.documentElement) return null;
      const c = parse(cs.backgroundColor);
      if (!c) return null;
      if (c.a === 0) continue;
      layers.push(c);
      if (c.a > 0.99) break;
    }
    let base = {r: 255, g: 255, b: 255, a: 1};
    if (layers.length && layers[layers.length - 1].a > 0.99) base = layers.pop();
    while (layers.length) base = over(layers.pop(), base);
    return base;
  }
  const DECOR = '.pj-dot, .gm-pj-dot';
  const out = [];
  for (const el of document.querySelectorAll(sel)) {
    if (el.closest('svg') || el.matches(DECOR) || !el.getClientRects().length) continue;
    const own = [...el.childNodes].filter(n => n.nodeType === 3)
      .map(n => n.textContent).join('').trim();
    if (!own) continue;
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden') continue;
    const fg = parse(cs.webkitTextFillColor) || parse(cs.color), b = bg(el);
    if (!fg || !b) continue;
    const l1 = lum(over(fg, b)), l2 = lum(b);
    const ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
    const size = parseFloat(cs.fontSize), bold = parseInt(cs.fontWeight, 10) >= 700;
    const large = size >= 24 || (size >= 18.66 && bold);
    const glyph = [...own].length === 1 && !/[\p{L}\p{N}]/u.test(own);
    if (ratio < (large || glyph ? 3 : 4.5))
      out.push([el.className || el.tagName, own.slice(0, 30), Math.round(ratio * 100) / 100]);
  }
  return out;
}"""


@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize("name", list(PAGES))
def test_dark_pages_keep_text_contrast(open_page, demo_stack, name, width):
    page, watch = open_page(width=width, theme="dark")
    path = PAGES[name].format(project=demo_stack.summary.showcase_project_id,
                              entity=demo_stack.summary.showcase_entity_id)
    page.goto(path, wait_until="networkidle")
    page.evaluate("() => document.querySelectorAll('main details').forEach(d => { d.open = true; })")
    page.wait_for_load_state("networkidle")
    assert page.evaluate(LOW_CONTRAST, "body *") == []
    assert page_problems(page, watch, demo_stack.summary, width=width) == []


def test_feed_chevron_reads_as_a_graphic_in_light(open_page, demo_stack):
    """The ▾ of a feed row shows that it opens: 3:1 on white (--faint2 had 2.45)."""
    page, _ = open_page(width=1440, theme="light")
    page.goto("/pulse", wait_until="networkidle")
    assert page.locator(".fx-chev").count() >= 1
    assert page.evaluate(LOW_CONTRAST, ".fx-chev") == []
