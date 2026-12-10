"""Task 8 (GitHub App): the commit kind gets its own, unambiguous initial +
color — the fallback (first letter "C") would otherwise collide with concept. The
hex mirrors in app.css/components.css must follow (kind_palette is the
single source of truth, CSS cannot import it). The graph scripts
have read it directly since a46 (F064, test_kind_palette_source.py)."""
from __future__ import annotations

from pathlib import Path

from ocellio.web.kind_palette import (KIND_COLORS, KIND_INITIALS, graph_palette, kind_color,
                                      kind_initial)

_STATIC = Path(__file__).resolve().parents[2] / "src" / "ocellio" / "web" / "static"


def test_commit_kind_has_own_initial_and_colour():
    assert kind_initial("commit") == "H"
    assert kind_initial("commit") != kind_initial("concept")
    assert kind_color("commit") == "#6a8a6a"
    assert "commit" in KIND_COLORS and "commit" in KIND_INITIALS


def test_palette_initials_and_colours_are_unique():
    initials = list(KIND_INITIALS.values())
    assert len(initials) == len(set(initials)), initials
    colours = list(KIND_COLORS.values())
    assert len(colours) == len(set(colours)), colours


def test_commit_colour_mirrored_in_css_and_graph_js():
    app_css = (_STATIC / "app.css").read_text(encoding="utf-8")
    comp_css = (_STATIC / "components.css").read_text(encoding="utf-8")
    assert ".kdot.k-commit{background:#6a8a6a}" in app_css
    assert ".kbadge.k-commit{color:#6a8a6a;background:color-mix(in oklab,#6a8a6a 16%,transparent)}" in app_css
    assert ".ego-node.k-commit{--kc:#6a8a6a}" in comp_css
    # a46 (F064): the D3 graph reads its palette from kind_palette (no JS mirror)
    assert graph_palette()["commit"] == ["H", "#6a8a6a"]
