from ocellio.web.graph_payload import build_graph_payload


def _n(i, kind="concept", ctx="dev", title=None):
    return {"id": i, "title": title or f"node-{i}", "kind": kind, "context": ctx}


def _e(i, s, d, label="relates_to"):
    return {"id": i, "src_id": s, "dst_id": d, "label": label}


def test_empty_input():
    p = build_graph_payload([], [], None)
    assert p["nodes"] == [] and p["edges"] == []
    assert p["meta"] == {"total_entities": 0, "total_edges": 0,
                         "orphan_count": 0, "context": None, "dropped_edges": 0}


def test_cross_boundary_edge_dropped_and_counted():
    nodes = [_n("a"), _n("b")]
    edges = [_e("e1", "a", "b"), _e("e2", "a", "ghost")]  # e2 endpoint not visible
    p = build_graph_payload(nodes, edges, None)
    assert len(p["edges"]) == 1
    assert p["edges"][0]["source"] == "a" and p["edges"][0]["target"] == "b"
    assert p["edges"][0]["relation"] == "relates_to"
    assert p["meta"]["dropped_edges"] == 1


def test_orphan_flag_and_count():
    nodes = [_n("a"), _n("b"), _n("c")]  # c has no edges
    edges = [_e("e1", "a", "b")]
    p = build_graph_payload(nodes, edges, "dev")
    by_id = {n["id"]: n for n in p["nodes"]}
    assert by_id["a"]["edge_count"] == 1 and by_id["a"]["is_orphan"] is False
    assert by_id["c"]["edge_count"] == 0 and by_id["c"]["is_orphan"] is True
    assert p["meta"]["orphan_count"] == 1
    assert p["meta"]["context"] == "dev"


def test_edge_count_undirected_and_each_edge_once():
    nodes = [_n("a"), _n("b")]
    edges = [_e("e1", "a", "b"), _e("e2", "b", "a")]
    p = build_graph_payload(nodes, edges, None)
    assert len(p["edges"]) == 2  # each directed edge appears once
    by_id = {n["id"]: n for n in p["nodes"]}
    assert by_id["a"]["edge_count"] == 2 and by_id["b"]["edge_count"] == 2
