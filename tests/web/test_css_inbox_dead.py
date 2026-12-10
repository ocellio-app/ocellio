"""Review a41: the v2 inbox in the Pulse is gone (addendum "Pulse v3") — its
selectors ``.inbox-row``/``.inbox-actions`` are no longer produced by any template
(pattern F038 in test_css_split.py). ``.inbox-empty`` stays: proposals.html
uses it. Since a43 (the next static release, plan C) ``static/pulse.js``
also names only ``.tri-bulk``."""
from __future__ import annotations

import re
from pathlib import Path

_WEB = Path(__file__).resolve().parents[2] / "src" / "ocellio" / "web"
_DEAD = re.compile(r"\.inbox-(?:row|actions)\b")


def test_inbox_selectors_are_gone_from_the_stylesheets():
    for f in sorted((_WEB / "static").glob("*.css")):
        selectors = " ".join(re.findall(r"([^{};]+)\{", f.read_text(encoding="utf-8")))
        assert not _DEAD.findall(selectors), f.name


def test_no_template_renders_them():
    for f in sorted((_WEB / "templates").glob("*.html")):
        assert not re.search(r"\binbox-(?:row|actions)\b", f.read_text(encoding="utf-8")), f.name


def test_pulse_js_no_longer_names_the_inbox():
    js = (_WEB / "static" / "pulse.js").read_text(encoding="utf-8")
    assert "inbox-actions" not in js and ".tri-bulk" in js
