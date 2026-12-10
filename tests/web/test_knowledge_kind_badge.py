"""a45 on a44 (review a44/a45): knowledge still carried "kbadge kb-round" — a44 removed
this second variant of the round kind badge, so the knowledge badges
fell back to the tinted square .kbadge (kind colour on its tint,
2.1–5.1:1). Knowledge now takes .kb like the project and entity pages, with
initials ≥ 12 px (previously 11/10/9 px)."""
from __future__ import annotations

import re
from pathlib import Path

import ocellio.web

_WEB = Path(ocellio.web.__file__).parent


def test_wissen_badges_are_kb_with_readable_initials():
    macro = (_WEB / "templates" / "_knowledge.html").read_text(encoding="utf-8")
    assert '<span class="kb wx-kb{{ size }} k-{{ slug }}" aria-hidden="true">' in macro
    js = (_WEB / "static" / "knowledge.js").read_text(encoding="utf-8")
    assert 'el("span", "kb wx-kb22 k-" + slug,' in js
    css = (_WEB / "static" / "knowledge.css").read_text(encoding="utf-8")
    sizes = dict(re.findall(r"\.kb\.wx-kb(\d+) \{[^}]*font-size: (\d+)px", css))
    assert set(sizes) == {"26", "22", "18"}
    assert min(int(px) for px in sizes.values()) >= 12
