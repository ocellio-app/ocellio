"""Graph v3 review a47: the contrast of the graph's initials and small texts as
the browser renders them, in both themes (a41 lesson: text ≥ 4.5:1). The
computed colours (color-mix results included) are resolved to sRGB on a
canvas, semi-transparent grounds composited over the page background; the
formulas themselves are pinned in tests/web/test_graph_contrast.py."""
from __future__ import annotations

import pytest

from graph_net import load, select

_RESOLVE = """(pairs) => {
  const c = document.createElement('canvas'); c.width = c.height = 1;
  const x = c.getContext('2d', {willReadFrequently: true});
  const page = getComputedStyle(document.body).getPropertyValue('--pagebg').trim();
  const px = (colours) => {
    x.clearRect(0, 0, 1, 1);
    for (const col of colours) { x.fillStyle = col; x.fillRect(0, 0, 1, 1); }
    return Array.from(x.getImageData(0, 0, 1, 1).data.slice(0, 3));
  };
  return pairs.map(([fg, bg]) => [px([page, fg]), px([page, bg])]);
}"""


def _lum(rgb) -> float:
    def lin(v):
        v /= 255
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = map(lin, rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _ratio(pair) -> float:
    a, b = _lum(pair[0]), _lum(pair[1])
    return (max(a, b) + 0.05) / (min(a, b) + 0.05)


_PAIRS = """() => {
  const cs = (el, p) => getComputedStyle(el)[p];
  const out = [];
  document.querySelectorAll('#graph-svg g.gn').forEach(g => {
    const i = g.querySelector(':scope > text.gn-i'), c = g.querySelector(':scope > circle.gn-c');
    if (i) out.push(['node ' + g.getAttribute('class') + ' ' + i.textContent,
                     cs(i, 'fill'), cs(c, 'fill')]);
  });
  document.querySelectorAll('.g-kb').forEach(b =>
    out.push(['badge ' + b.className + ' ' + b.textContent, cs(b, 'color'), cs(b, 'backgroundColor')]));
  const stand = document.querySelector('#graph-stand');
  out.push(['stand label', cs(stand.querySelector('.gs-label'), 'color'), cs(stand, 'backgroundColor')]);
  const hint = document.querySelector('.graph-keyhint');
  out.push(['keyhint', cs(hint, 'color'), cs(hint, 'backgroundColor')]);
  return out;
}"""


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_initials_badges_and_small_texts_reach_4_5(open_page, demo_stack, theme):
    page, _ = open_page(theme=theme)
    data = load(page)
    hub = next(i for i, n in enumerate(data["nodes"]) if n["edge_count"] >= 4)
    select(page, hub)                                  # panel badges: 26 px + neighbours 22 px
    page.wait_for_function("() => document.querySelectorAll('.g-kb.g-kb-22').length")
    rows = page.evaluate(_PAIRS)
    resolved = page.evaluate(_RESOLVE, [[fg, bg] for _name, fg, bg in rows])
    kinds = {r[0].split()[0] for r in rows}
    assert kinds == {"node", "badge", "stand", "keyhint"}
    low = [(name, round(_ratio(pair), 2)) for (name, _fg, _bg), pair in zip(rows, resolved)
           if _ratio(pair) < 4.5]
    assert low == []
    assert any("is-project" in name for name, _fg, _bg in rows)
