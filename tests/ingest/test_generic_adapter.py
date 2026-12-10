import pytest
from ocellio.ingest.adapters.generic import parse_generic, GenericParseError


def test_parse_generic_doc_ok():
    node, edges = parse_generic({
        "kind": "document", "title": "Runbook X", "context": "dev",
        "body": "...", "properties": {"document_type": "runbook"},
        "links": [{"to_id": "abc", "relation": "documents"}],
    })
    assert node["kind"] == "document"
    assert node["title"] == "Runbook X"
    assert node["context"] == "dev"
    assert edges == [{"to_id": "abc", "relation": "documents"}]


def test_parse_generic_signal_ok():
    node, edges = parse_generic({
        "kind": "fact", "title": "CI red", "context": "dev",
        "properties": {"signal_type": "ci", "severity": "high"},
    })
    assert node["kind"] == "fact"
    assert edges == []


def test_parse_generic_missing_kind_raises():
    with pytest.raises(GenericParseError):
        parse_generic({"title": "no kind", "context": "dev"})


def test_parse_generic_blank_title_raises():
    with pytest.raises(GenericParseError):
        parse_generic({"kind": "note", "title": "  ", "context": "dev"})


def test_parse_generic_bad_link_raises():
    with pytest.raises(GenericParseError):
        parse_generic({"kind": "note", "title": "t", "context": "dev",
                       "links": [{"relation": "documents"}]})


def test_parse_generic_missing_context_raises():
    with pytest.raises(GenericParseError, match="'context' is required"):
        parse_generic({"kind": "note", "title": "t"})
