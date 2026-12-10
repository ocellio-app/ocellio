from ocellio.ingest.adapters.github import parse_entity_refs

U1 = "06a2025f-03f1-7f4d-8000-42c05f873b26"
U2 = "06a3405e-7e4c-70f4-8000-e10948555506"


def test_parse_refs_trailer_plain_and_ocellio_prefix():
    assert parse_entity_refs(f"fix\n\nRefs: {U1}") == [U1]
    assert parse_entity_refs(f"fix\n\nRefs: ocellio:{U1}") == [U1]


def test_parse_refs_double_bracket_forms():
    assert parse_entity_refs(f"touches [[{U1}]] and [[entities:{U2}]]") == [U1, U2]


def test_parse_refs_dedup_and_lowercase():
    assert parse_entity_refs(f"[[{U1.upper()}]] Refs: {U1}") == [U1]


def test_parse_refs_none_when_absent():
    assert parse_entity_refs("just a normal commit") == []
