"""Readability scan for the browser net (a43, "ordentlich und lesbar"): font
size and contrast of every element with its own text, HTML and SVG alike.

Replaces the hand-parsing checker that test_projekt_contrast.py had (same
layering idea as LOW_CONTRAST in test_link_contrast.py): colours are not
parsed by hand but painted on a 1x1 canvas, so oklab(), oklch(),
color(srgb …) and the alpha of color-mix(…, transparent) composite exactly as
the browser does — the badges on oklab fills are no longer skipped. The
background of a text is every translucent fill up the tree onto the first
opaque one; an SVG initial sits on its disc (.ego-disc) first. Sizes of SVG
text are the rendered ones (font-size × the scale of the viewBox).

scan(page, scope, rules) → one dict per text element with the raw size and
ratio; problems(rows) → the rows below their minimum size or contrast. The
comparison is unrounded — WCAG does not round, 4.499:1 fails 4.5:1 — and
only the report rounds. rules: [(selector, min_px), …] — an element inside a
matching ancestor needs at least that size (the largest of all matches, or
with last_wins=True the last matching rule — a page-wide default first,
exceptions after it); everything else 12 px. Since a44 the one scanner for
the project and the entity page. A lone
symbol (● → ⇄) is exempt from the size floor and, like large text, needs 3:1
instead of 4.5:1 (WCAG 1.4.3 / 1.4.11).
"""
from __future__ import annotations

from collections.abc import Sequence

SCAN_JS = r"""([scope, rules, lastWins]) => {
  const cv = document.createElement('canvas'); cv.width = cv.height = 1;
  const cx = cv.getContext('2d', {willReadFrequently: true});
  const SENT = 'rgba(1, 2, 3, 0.5)';
  function valid(c) { cx.fillStyle = SENT; const s0 = cx.fillStyle; cx.fillStyle = c || SENT;
    return cx.fillStyle !== s0; }
  function alpha(c) { cx.clearRect(0, 0, 1, 1); cx.fillStyle = c; cx.fillRect(0, 0, 1, 1);
    return cx.getImageData(0, 0, 1, 1).data[3] / 255; }
  // layers top → bottom, painted onto white like the canvas of the page.
  function flat(layers) { cx.clearRect(0, 0, 1, 1); cx.fillStyle = '#fff'; cx.fillRect(0, 0, 1, 1);
    for (let i = layers.length - 1; i >= 0; i--) { cx.fillStyle = layers[i]; cx.fillRect(0, 0, 1, 1); }
    const d = cx.getImageData(0, 0, 1, 1).data; return [d[0], d[1], d[2]]; }
  function lum(c) { const f = v => { v /= 255;
      return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
    return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2]); }
  function bgLayers(el) { const out = [];
    for (let e = el; e; e = e.parentElement) {
      const cs = getComputedStyle(e);
      if (cs.backgroundImage !== 'none' && e !== document.body
          && e !== document.documentElement) return null;
      const c = cs.backgroundColor;
      if (!valid(c)) return null;
      const a = alpha(c);
      if (a === 0) continue;
      out.push(c);
      if (a > 0.99) break;
    }
    return out; }
  const out = [];
  for (const el of document.querySelectorAll(scope)) {
    const svg = el instanceof SVGElement;
    if (svg && el.tagName !== 'text') continue;
    const own = (svg ? el.textContent : [...el.childNodes].filter(n => n.nodeType === 3)
      .map(n => n.textContent).join('')).trim();
    if (!own || el.closest('.sr-only')) continue;
    const box = el.getBoundingClientRect();
    if (!el.getClientRects().length || box.width <= 1 || box.height <= 1) continue;
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden') continue;
    const px = parseFloat(cs.fontSize) * (svg ? el.getScreenCTM().a : 1);
    let need = 12;
    for (const [sel, min] of rules) if (el.closest(sel)) need = lastWins ? min : Math.max(need, min);
    let layers = bgLayers(el);
    if (layers && svg && el.parentNode.querySelector('.ego-disc'))
      layers = [getComputedStyle(el.parentNode.querySelector('.ego-disc')).fill, ...layers];
    let ratio = null;
    if (layers) { const fg = svg ? cs.fill : cs.webkitTextFillColor;
      const l1 = lum(flat([fg, ...layers])), l2 = lum(flat(layers));
      ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05); }
    const bold = parseInt(cs.fontWeight, 10) >= 700;
    const glyph = [...own].length === 1 && !/[\p{L}\p{N}]/u.test(own);
    out.push({cls: (svg ? el.getAttribute('class') : el.className) || el.tagName,
              text: own.slice(0, 40), px, need, glyph, ratio,
              min_ratio: glyph || px >= 24 || (px >= 18.66 && bold) ? 3 : 4.5});
  }
  return out;
}"""


def scan(page, scope: str, rules: Sequence[tuple[str, float]] = (), *,
         last_wins: bool = False) -> list[dict]:
    return page.evaluate(SCAN_JS, [scope, [list(r) for r in rules], last_wins])


def problems(rows: list[dict]) -> list[str]:
    """Readable report of every row below its size or contrast floor; a row
    whose background the scan cannot resolve (a gradient) counts as one."""
    out = []
    for r in rows:
        where = f"{r['cls']!s:.40} \"{r['text']}\""
        # SVG sizes are font-size × CTM — 0.01 px of float noise is no defect.
        if not r["glyph"] and r["px"] < r["need"] - 0.01:
            out.append(f"{where}: {r['px']:.2f} px < {r['need']} px")
        if r["ratio"] is None:
            out.append(f"{where}: background cannot be determined")
        elif r["ratio"] < r["min_ratio"]:
            out.append(f"{where}: contrast {r['ratio']:.4f}:1 < {r['min_ratio']}:1")
    return out
