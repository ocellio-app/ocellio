from ocellio.ingest.validation import validate_node_write


def test_unknown_kind_is_noop():
    assert validate_node_write("concept", {}, []) == []
    assert validate_node_write(None, {}, []) == []


def test_commit_missing_sha_is_violation():
    v = validate_node_write("commit", {}, [{"to_id": "x", "relation": "implements"}])
    assert any(x.field == "sha" and x.code == "required_prop_missing" for x in v)


def test_commit_missing_implements_edge_is_violation():
    v = validate_node_write("commit", {"sha": "abc"}, [])
    assert any(x.code == "required_edge_missing" for x in v)


def test_commit_valid_is_clean():
    v = validate_node_write("commit", {"sha": "abc"},
                            [{"to_id": "x", "relation": "implements"}])
    assert v == []


def test_document_offenum_document_type_is_violation():
    v = validate_node_write("document", {"document_type": "marketing"}, [])
    assert any(x.field == "document_type" and x.code == "enum_violation" for x in v)


def test_document_without_document_type_is_clean():
    assert validate_node_write("document", {"owner": "owner"}, []) == []


def test_alias_kind_is_canonicalized_for_lookup():
    # A case/punctuation alias must resolve to the commit contract WITHOUT any
    # DB registration — the gate normalizes via canonical_key, so it cannot be
    # dodged by sending "Commit" before the kind is registered.
    v = validate_node_write("Commit", {}, [])
    assert any(x.field == "sha" and x.code == "required_prop_missing" for x in v)
    assert any(x.code == "required_edge_missing" for x in v)
