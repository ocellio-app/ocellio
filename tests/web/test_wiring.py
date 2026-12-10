"""Wiring / no-dead-code guards for the UI overhaul: every asset a template
references exists on disk, no inline styles slip past the CSP, the history
endpoint is consumed, and removed assets stay gone."""
import re
from pathlib import Path

import ocellio.web

_WEB = Path(ocellio.web.__file__).parent
_TPL = _WEB / "templates"
_STATIC = _WEB / "static"
_ASSET_RE = re.compile(r"/assets/\{\{ asset_v \}\}/([A-Za-z0-9_.\-/]+)")


def _all_templates():
    return sorted(_TPL.glob("*.html"))


def test_every_referenced_asset_exists():
    missing = []
    for tpl in _all_templates():
        for asset in _ASSET_RE.findall(tpl.read_text()):
            if not (_STATIC / asset).exists():
                missing.append(f"{tpl.name} → {asset}")
    assert not missing, f"referenced assets missing on disk: {missing}"


def test_no_inline_styles_in_templates():
    offenders = [t.name for t in _all_templates() if "style=" in t.read_text()]
    assert not offenders, f"inline style= found (CSP forbids it): {offenders}"


def test_ledger_js_removed_and_unreferenced():
    assert not (_STATIC / "ledger.js").exists()
    for tpl in _all_templates():
        assert "ledger.js" not in tpl.read_text(), tpl.name


def test_nav_tabs_have_no_transition_all():
    css = (_STATIC / "app.css").read_text()
    block = css.split(".nav-tab {", 1)[1].split("}", 1)[0]
    assert "all" not in block.replace("align-items", "")


def test_graph_js_consumes_the_moved_endpoint():
    # a47: the sidebar "Was sich bewegt hat" lives in graph-feed.js
    assert "/api/graph/moved" in (_STATIC / "graph-feed.js").read_text()


def test_overhaul_js_present_and_wired():
    for name, tpl in [("nav.js", "base.html"), ("knowledge.js", "knowledge.html")]:
        assert (_STATIC / name).exists(), name
        assert name in (_TPL / tpl).read_text(), f"{name} not referenced in {tpl}"


def test_entities_assets_removed_and_unreferenced():
    """The old client sort/chip table was removed without replacement (S5-C task 3):
    entities.js/entities.html may be neither on disk nor referenced."""
    assert not (_STATIC / "entities.js").exists()
    assert not (_TPL / "entities.html").exists()
    for tpl in _all_templates():
        assert "entities.js" not in tpl.read_text(), tpl.name


def test_new_tokens_present_in_both_themes():
    css = (_STATIC / "tokens.css").read_text()
    light, dark = css.split(':root[data-theme="dark"]', 1)
    for tok in ("--line2", "--faint2", "--pagebg"):
        assert tok in light and tok in dark, tok


def test_cmdk_js_view_all_footer_link_build():
    """S5-C Task 4: the ⌘K palette's "Alle {total} Treffer anzeigen →" row
    must be built with encodeURIComponent against /entities?q=, gated on the
    /api/search `total` field, and never via innerHTML (CSP/XSS contract)."""
    js = (_STATIC / "cmdk.js").read_text()
    assert '"/entities?q=" + encodeURIComponent(q)' in js
    assert "d.total_capped" in js and "d.total > 8" in js
    assert ".innerHTML" not in js  # actual usage, not the doc-comment mentioning it


def test_read_only_no_node_crud_buttons():
    """Projekte/Entities/Graph must offer no node create/edit affordance."""
    forbidden = ["Entität erstellen", "Entität bearbeiten", "Neue Entität",
                 "Create entity", "Edit entity"]
    for tpl in ("projects.html", "project_detail.html", "knowledge.html", "graph.html"):
        text = (_TPL / tpl).read_text()
        for bad in forbidden:
            assert bad not in text, f"{tpl}: {bad}"
