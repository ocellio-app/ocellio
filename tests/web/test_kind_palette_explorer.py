"""Review a43: explorer.css carries a fourth hex copy of the kind palette with the round
kind badge ``.kb`` (besides app.css, components.css and graph.js).
kind_palette is the single source of truth, CSS cannot import it —
this test keeps the copy in sync for ALL kinds."""
from __future__ import annotations

from pathlib import Path

from ocellio.web.kind_palette import KIND_COLORS

_STATIC = Path(__file__).resolve().parents[2] / "src" / "ocellio" / "web" / "static"


def test_explorer_kind_badges_mirror_the_palette():
    css = (_STATIC / "explorer.css").read_text(encoding="utf-8")
    missing = [kind for kind, hex_ in KIND_COLORS.items()
               if f".kb.k-{kind}{{--kc:{hex_}}}" not in css]
    assert missing == []
