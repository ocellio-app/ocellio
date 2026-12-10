from ocellio.ingest.contracts import KIND_CONTRACTS, KindContract


def test_commit_contract_requires_sha_and_implements():
    c = KIND_CONTRACTS["commit"]
    assert "sha" in c.required_props
    assert "implements" in c.required_edge_relations


def test_document_contract_constrains_document_type_enum():
    c = KIND_CONTRACTS["document"]
    assert "document_type" in c.enum_props
    assert "runbook" in c.enum_props["document_type"]
    # document_type is enum-checked but NOT required (keeps MCP backlog green)
    assert "document_type" not in c.required_props


def test_unknown_kind_has_no_contract():
    assert KIND_CONTRACTS.get("concept") is None


def test_kindcontract_fields_default_empty():
    c = KindContract()
    assert c.required_props == ()
    assert c.enum_props == {}
    assert c.required_edge_relations == ()


def test_task_contract_enforces_pm_agent_vocabulary():
    from ocellio.ingest.validation import validate_node_write
    assert validate_node_write("task", {"status": "in_progress", "priority": "P1"}, []) == []
    bad = validate_node_write("task", {"status": "backlog", "priority": "high"}, [])
    assert {v.field for v in bad} == {"status", "priority"}
    assert all(v.code == "enum_violation" for v in bad)
    # enum only if present: a task without status/priority fields stays contract-conformant
    assert validate_node_write("task", {}, []) == []
