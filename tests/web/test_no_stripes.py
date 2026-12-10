"""No coloured stripes on cards, notices or blocks (owner 2026-12-08: after the
left frames, "auch oben, rechts oder unten, will ich diese nicht mehr sehen").
Colour stays where it carries meaning in place: numbers, dots, badges, the
graph. Tied to ASSET_V (test_asset_version.py)."""
import re
from pathlib import Path

_STATIC = Path(__file__).resolve().parents[2] / "src" / "ocellio" / "web" / "static"
# graph.css draws legend glyphs (a dashed line stands for a cross edge), not frames.
_SHEETS = sorted(p for p in _STATIC.glob("*.css") if p.name != "graph.css")


def test_no_thick_one_sided_borders():
    rule = re.compile(r"border-(?:top|right|bottom|left)\s*:\s*[2-9]px")
    found = {p.name: rule.findall(p.read_text()) for p in _SHEETS}
    assert {k: v for k, v in found.items() if v} == {}


def test_no_stripe_pseudo_elements():
    stripe = re.compile(r"inset:\s*0 0 auto 0;\s*height:\s*[1-4]px")
    assert [p.name for p in _SHEETS if stripe.search(p.read_text())] == []


def test_board_status_moves_to_a_dot():
    css = (_STATIC / "components.css").read_text()
    assert ".boardp-h::before" in css and "background: var(--st-cur, var(--faint2))" in css


def test_tinted_boxes_have_no_coloured_frame():
    """Boxes on a tinted surface keep the tint, not a coloured frame: Review in
    Pulse, the prompts callout, notices, the token box, proposal group heads."""
    import re as _re
    for sheet, selector in (("pulse.css", ".pv-decide"), ("settings.css", ".set-callout"),
                            ("app.css", ".flash"), ("app.css", ".token-box"),
                            ("app.css", "#share-error.alert-danger"), ("app.css", ".share-success"),
                            ("components.css", ".tri-head"), ("knowledge.css", ".wx-skills")):
        css = (_STATIC / sheet).read_text()
        block = css[css.index(selector + " {"):]
        block = block[:block.index("}")]
        assert "border: 1px solid transparent;" in block, selector
        assert not _re.search(r"border[^;]*var\(--(accent|ok|danger)", block), selector
