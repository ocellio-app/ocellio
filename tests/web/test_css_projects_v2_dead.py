"""a43: project list and project detail run on the v3 anatomy
(explorer.css), the project history on _feedx.html — _feed.html and the
day summaries are gone (spec §5.4, ADR N1). Their selectors in
components.css are no longer produced by any template (pattern F038 like
test_css_inbox_dead.py). ``.pj-head``, ``.kindtag`` and ``.statsfoot`` stay:
the board page uses them; ``.segbar-seg`` is still carried by the task bars."""
from __future__ import annotations

import re
from pathlib import Path

_WEB = Path(__file__).resolve().parents[2] / "src" / "ocellio" / "web"
_GONE = ("feed-day", "feed-row", "feed-ico", "feed-proj", "feed-source", "feed-summary",
         "feed-items", "feed-rel", "feed-inline", "chip-branch", "bd-created", "bd-linked",
         "bd-updated", "bd-other", "segbar", "pj-card", "pj-last", "pj-tasks", "cols-8-4",
         "pj-desc", "kind-h", "kind-list", "kind-link", "board-cta")
_SELECTOR = re.compile(r"\.(" + "|".join(map(re.escape, _GONE)) + r")(?![\w-])")
_CLASS = re.compile(r"(?<![\w-])(" + "|".join(map(re.escape, _GONE)) + r")(?![\w-])")


def test_v2_project_selectors_are_gone_from_the_stylesheets():
    for f in sorted((_WEB / "static").glob("*.css")):
        selectors = " ".join(re.findall(r"([^{};]+)\{", f.read_text(encoding="utf-8")))
        assert not _SELECTOR.findall(selectors), f.name


def test_no_template_renders_them():
    assert not (_WEB / "templates" / "_feed.html").exists()
    for f in sorted((_WEB / "templates").glob("*.html")):
        classes = " ".join(re.findall(r'class="([^"]*)"', f.read_text(encoding="utf-8")))
        assert not _CLASS.findall(classes), f.name
