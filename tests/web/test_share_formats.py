"""Unit tests for share output-format negotiation + serialisers (v1 parity)."""
import datetime as dt
import json

from ocellio.web.share_formats import (
    parse_share_format,
    render_shared_entity_json,
    render_shared_entity_markdown,
)


class _Q:
    """Minimal query-mapping stand-in (mirrors Starlette QueryParams.get)."""
    def __init__(self, d):
        self._d = d

    def get(self, k):
        return self._d.get(k)


# --------------------------------------------------------------------------- #
# format negotiation
# --------------------------------------------------------------------------- #
def test_default_is_html():
    assert parse_share_format(_Q({})) == "html"


def test_raw_bare_is_markdown():
    assert parse_share_format(_Q({"raw": ""})) == "md"


def test_raw_json_is_json():
    assert parse_share_format(_Q({"raw": "json"})) == "json"


def test_format_md_and_markdown_alias():
    assert parse_share_format(_Q({"format": "md"})) == "md"
    assert parse_share_format(_Q({"format": "markdown"})) == "md"


def test_format_json():
    assert parse_share_format(_Q({"format": "json"})) == "json"


def test_raw_wins_over_format():
    assert parse_share_format(_Q({"raw": "json", "format": "md"})) == "json"


def test_unknown_raw_falls_back_to_html():
    assert parse_share_format(_Q({"raw": "xml"})) == "html"


def test_unknown_format_falls_back_to_html():
    assert parse_share_format(_Q({"format": "pdf"})) == "html"


# --------------------------------------------------------------------------- #
# serialisers
# --------------------------------------------------------------------------- #
def _node(**over):
    base = {
        "id": "11111111-1111-1111-1111-111111111111",
        "kind": "concept", "title": "Vector indexes", "body": "## H\n\nbody text",
        "properties": {"priority": "high"}, "context": "dev", "status": "active",
        "version": 3, "created_at": dt.datetime(2026, 6, 1, 12, 0),
        "updated_at": dt.datetime(2026, 6, 2, 9, 30), "created_by": "u1", "updated_by": "u1",
    }
    base.update(over)
    return base


def test_markdown_has_title_body_metadata_and_footer():
    md = render_shared_entity_markdown(_node())
    assert md.startswith("# Vector indexes")
    assert "## H\n\nbody text" in md
    assert "**kind:** concept" in md
    assert "**context:** dev" in md
    assert "**status:** active" in md
    assert '"priority": "high"' in md           # attributes fence
    assert "*Shared via ocellio — read-only snapshot, one-time link.*" in md


def test_markdown_omits_attributes_fence_when_empty():
    md = render_shared_entity_markdown(_node(properties={}))
    assert "```json" not in md
    assert "**kind:** concept" in md            # metadata still present


def test_markdown_handles_str_properties():
    md = render_shared_entity_markdown(_node(properties='{"a": 1}'))
    assert '"a": 1' in md


def test_json_includes_full_payload_and_strips_attribution():
    out = json.loads(render_shared_entity_json(_node()))
    assert out["version"] == 3
    assert out["created_at"] == "2026-06-01T12:00:00"
    assert out["updated_at"] == "2026-06-02T09:30:00"
    assert out["attributes"] == {"priority": "high"}
    assert "created_by" not in out and "updated_by" not in out
