"""Review a40, finding 3: a sub-project node carries its own project in the graph
payload (project_id, pj_idx, meta.projects) — spec §5.6: project node
in project colour, hulls per project and flat. The cross rule (project sets,
a sub-project belongs to its parent project) remains unaffected."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ocellio.web.graph_payload import add_pulse_fields, build_graph_payload
from ocellio.web.project_sets import build_membership
from ocellio.web.pulse_data import project_color_idx

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=timezone.utc)
P = "00000000-0000-0000-0000-0000000000a1"
S = "00000000-0000-0000-0000-0000000000a2"
IN_S = "00000000-0000-0000-0000-0000000000a3"
IN_P = "00000000-0000-0000-0000-0000000000a4"


def _node(nid: str, kind: str, title: str) -> dict:
    return {"id": nid, "title": title, "kind": kind, "context": "dev",
            "created_at": NOW - timedelta(days=30), "updated_at": NOW - timedelta(days=1)}


NODES = {
    P: _node(P, "project", "Parent"), S: _node(S, "project", "Sub"),
    IN_S: _node(IN_S, "task", "in S"), IN_P: _node(IN_P, "task", "in P"),
}
PART_OF = [{"src_id": S, "dst_id": P}, {"src_id": IN_S, "dst_id": S},
           {"src_id": IN_P, "dst_id": P}]


def _payload(keys: list[str]) -> dict:
    rows = {k: {**v, "status": "active"} for k, v in NODES.items()}
    projects = {k: v for k, v in rows.items() if v["kind"] == "project"}
    proj_of = build_membership(rows, projects, PART_OF)
    nodes = [NODES[k] for k in keys]
    edges = [{"id": f"e{i}", "src_id": e["src_id"], "dst_id": e["dst_id"],
              "label": "part_of"} for i, e in enumerate(PART_OF)]
    return add_pulse_fields(build_graph_payload(nodes, edges, None), nodes,
                           proj_of=proj_of, since=None, now=NOW)


def test_subproject_node_is_its_own_project():
    p = _payload([P, S, IN_S, IN_P])
    by_id = {n["id"]: n for n in p["nodes"]}
    assert by_id[S]["project_id"] == S
    assert by_id[S]["pj_idx"] == project_color_idx(S)
    assert by_id[IN_S]["project_id"] == S                       # member: its project
    assert by_id[P]["project_id"] == P
    assert {(m["id"], m["title"], m["node_count"]) for m in p["meta"]["projects"]} == {
        (P, "Parent", 2), (S, "Sub", 2)}


def test_subproject_without_members_in_the_payload_still_listed():
    p = _payload([S, IN_P])
    assert {(m["id"], m["node_count"]) for m in p["meta"]["projects"]} == {(S, 1), (P, 1)}
