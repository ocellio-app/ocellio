"""Graph v3 review a47 (a41 lesson: text ≥ 4.5:1 in both themes): the initials
of the graph sit on or in kind and project colours, and several of those are
too light for a white or a coloured letter (task 2.9:1, pj-3 3.1:1). graph.css
darkens them in oklab; this test reads the mix percentages from graph.css and
the colours from kind_palette / tokens.css and checks every combination with
the WCAG formula — so a new kind, a new project colour or a lighter mix fails
here, not in an acceptance screenshot. It also pins the CSS mirror of the
kind palette for the panel badge (Plan A1: kind colours via k-{slug})."""
from __future__ import annotations

import math
import re
from pathlib import Path

import ocellio.web
from ocellio.web.kind_palette import KIND_COLORS

_STATIC = Path(ocellio.web.__file__).parent / "static"
_CSS = (_STATIC / "graph.css").read_text(encoding="utf-8")
_TOKENS = (_STATIC / "tokens.css").read_text(encoding="utf-8")
FALLBACK = "#888888"          # graph-core.js G.FALLBACK_COLOR, the badge's var() default
WHITE, BLACK = "#ffffff", "#000000"


def _rgb(h: str) -> tuple[float, ...]:
    h = h.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return tuple(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))


def _lin(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _gamma(c: float) -> float:
    return 12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055


def _oklab(rgb):
    r, g, b = map(_lin, rgb)
    lms = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b,
           0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b,
           0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b)
    lc, mc, sc = (math.copysign(abs(x) ** (1 / 3), x) for x in lms)
    return (0.2104542553 * lc + 0.7936177850 * mc - 0.0040720468 * sc,
            1.9779984951 * lc - 2.4285922050 * mc + 0.4505937099 * sc,
            0.0259040371 * lc + 0.7827717662 * mc - 0.8086757660 * sc)


def _srgb(lab):
    L, a, b = lab
    lc, mc, sc = (L + 0.3963377774 * a + 0.2158037573 * b,
                  L - 0.1055613458 * a - 0.0638541728 * b,
                  L - 0.0894841775 * a - 1.2914855480 * b)
    lc, mc, sc = lc ** 3, mc ** 3, sc ** 3
    rgb = (4.0767416621 * lc - 3.3077115913 * mc + 0.2309699292 * sc,
           -1.2684380046 * lc + 2.6097574011 * mc - 0.3413193965 * sc,
           -0.0041960863 * lc - 0.7034186147 * mc + 1.7076147010 * sc)
    return tuple(min(1.0, max(0.0, _gamma(c))) for c in rgb)


def mix(c1: str, pct: float, c2: str) -> tuple[float, ...]:
    """color-mix(in oklab, c1 pct%, c2)."""
    a, b = _oklab(_rgb(c1)), _oklab(_rgb(c2))
    t = pct / 100
    return _srgb(tuple(a[i] * t + b[i] * (1 - t) for i in range(3)))


def contrast(x, y) -> float:
    def lum(rgb):
        r, g, b = map(_lin, rgb)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    lx, ly = lum(x), lum(y)
    return (max(lx, ly) + 0.05) / (min(lx, ly) + 0.05)


def _pct(pattern: str) -> float:
    m = re.search(pattern, _CSS, re.S)
    assert m, pattern
    return float(m.group(1))


def _token(name: str, *, dark: bool) -> str:
    block = _TOKENS.split("[data-theme=\"dark\"]", 1)[1] if dark else _TOKENS
    m = re.search(rf"{name}:\s*(#[0-9a-fA-F]{{6}})", block)
    assert m, (name, dark)
    return m.group(1)


def _node_fill(*, dark: bool) -> str:
    if dark:
        m = re.search(r'data-theme="dark"\] body\.graph-page \{ --g-node: (#[0-9a-f]{6})', _CSS)
    else:
        m = re.search(r"body\.graph-page \{[^}]*--g-node: (#[0-9a-f]{6})", _CSS)
    assert m, dark
    return m.group(1)


def test_node_initials_on_the_node_fill_in_both_themes():
    pct = _pct(r"\.gn-i \{[^}]*fill: color-mix\(in oklab, currentColor (\d+)%, #000\)")
    for dark in (False, True):
        fill = _rgb(_node_fill(dark=dark))
        for kind, colour in {**KIND_COLORS, "?": FALLBACK}.items():
            assert contrast(mix(colour, pct, BLACK), fill) >= 4.5, (kind, dark)


def test_white_initials_of_the_panel_badge_and_the_project_node():
    badge = _pct(r"\.g-kb \{[^}]*background: color-mix\(in oklab, var\(--kc, #888888\) (\d+)%, #000\)")
    for kind, colour in {**KIND_COLORS, "?": FALLBACK}.items():
        assert contrast(_rgb(WHITE), mix(colour, badge, BLACK)) >= 4.5, kind
    project = _pct(r"\.gn\.is-project \.gn-c \{ fill: color-mix\(in oklab, var\(--pj-cur\) (\d+)%, #000\)")
    assert re.search(r"\.gn\.is-project \.gn-i \{[^}]*fill: #fff", _CSS)
    colours = re.search(r"--pj-0: (#\w{6}); --pj-1: (#\w{6}); --pj-2: (#\w{6}); "
                        r"--pj-3: (#\w{6}); --pj-4: (#\w{6})", _TOKENS).groups()
    for i, colour in enumerate(colours):
        assert contrast(_rgb(WHITE), mix(colour, project, BLACK)) >= 4.5, f"pj-{i}"


def test_the_panel_badge_mirrors_the_palette():
    for kind, colour in KIND_COLORS.items():
        assert f".g-kb.k-{kind}{{--kc:{colour}}}" in _CSS, kind


def test_small_graph_texts_use_muted_on_their_ground():
    for rule in (r"\.graph-stand \.gs-label \{[^}]*color: var\(--(\w+)\)",
                 r"\.graph-keyhint \{[^}]*color: var\(--(\w+)\)"):
        assert re.search(rule, _CSS).group(1) == "muted", rule
    assert re.search(r"\.graph-keyhint \{[^}]*background: color-mix\(in oklab, var\(--panel\) 92%",
                     _CSS)
    for dark in (False, True):
        muted = _rgb(_token("--muted", dark=dark))
        ground = mix(_token("--panel", dark=dark), 92, _token("--pagebg", dark=dark))
        assert contrast(muted, ground) >= 4.5, dark
