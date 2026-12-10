"""Puls v3 B7 (a40, node fields): add_pulse_fields additively extends the /api/graph payload
— nodes ``project_id``, ``pj_idx``, ``created_at``, ``is_new``,
``quiet``; ``meta.projects`` and ``meta.since``. The v1 fields stay
unchanged (contract). Pure function, no DB."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone

from ocellio.web.graph_payload import add_pulse_fields, build_graph_payload
from ocellio.web.project_sets import build_membership
from ocellio.web.pulse_data import project_color_idx

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=timezone.utc)
P = "00000000-0000-0000-0000-000000000001"
Q = "00000000-0000-0000-0000-000000000002"


def _node(nid: str, kind: str, *, created_days: float, updated_days: float) -> dict:
    return {"id": nid, "title": f"t-{nid[-2:]}", "kind": kind, "context": "dev",
            "created_at": NOW - timedelta(days=created_days),
            "updated_at": NOW - timedelta(days=updated_days)}


NEW_IN_P = "00000000-0000-0000-0000-000000000011"
OLD_IN_P = "00000000-0000-0000-0000-000000000012"
QUIET = "00000000-0000-0000-0000-000000000013"
IN_Q = "00000000-0000-0000-0000-000000000014"

NODES = [
    _node(P, "project", created_days=40, updated_days=1),
    _node(Q, "project", created_days=40, updated_days=30),
    _node(NEW_IN_P, "task", created_days=0.5, updated_days=0.5),
    _node(OLD_IN_P, "task", created_days=20, updated_days=20),
    _node(QUIET, "note", created_days=30, updated_days=30),
    _node(IN_Q, "task", created_days=5, updated_days=5),
]
EDGES = [
    {"id": "e1", "src_id": NEW_IN_P, "dst_id": P, "label": "part_of"},
    {"id": "e2", "src_id": OLD_IN_P, "dst_id": P, "label": "part_of"},
    {"id": "e3", "src_id": IN_Q, "dst_id": Q, "label": "part_of"},
    {"id": "e4", "src_id": OLD_IN_P, "dst_id": IN_Q, "label": "mentions"},
]


def _membership():
    rows = {n["id"]: {**n, "status": "active"} for n in NODES}
    projects = {k: v for k, v in rows.items() if v["kind"] == "project"}
    part_of = [e for e in EDGES if e["label"] == "part_of"]
    return build_membership(rows, projects, part_of)


def _payload(since):
    base = build_graph_payload(NODES, EDGES, None)
    return base, add_pulse_fields(copy.deepcopy(base), NODES, proj_of=_membership(),
                                 since=since, now=NOW)


def test_old_fields_stay_exactly_as_built():
    base, enriched = _payload(NOW - timedelta(days=2))
    old_keys = {"id", "title", "kind", "context", "edge_count", "is_orphan"}
    assert [{k: n[k] for k in old_keys} for n in enriched["nodes"]] == base["nodes"]
    assert enriched["edges"] == base["edges"]
    assert {k: enriched["meta"][k] for k in base["meta"]} == base["meta"]
    new_keys = {"project_id", "pj_idx", "created_at", "is_new", "quiet",
                "created_label"}                               # created_label: a47
    assert all(set(n) == old_keys | new_keys for n in enriched["nodes"])
    assert set(enriched["meta"]) == set(base["meta"]) | {"projects", "since"}


def test_project_membership_and_colour():
    _, p = _payload(None)
    by_id = {n["id"]: n for n in p["nodes"]}
    assert by_id[NEW_IN_P]["project_id"] == P
    assert by_id[NEW_IN_P]["pj_idx"] == project_color_idx(P)
    assert by_id[P]["project_id"] == P                          # project node: itself
    assert by_id[QUIET]["project_id"] is None and by_id[QUIET]["pj_idx"] is None


def test_is_new_follows_the_marker_or_the_fourteen_day_window():
    _, with_marker = _payload(NOW - timedelta(days=2))
    new = {n["id"] for n in with_marker["nodes"] if n["is_new"]}
    assert new == {NEW_IN_P}
    assert with_marker["meta"]["since"] == "2026-09-27T12:00:00+00:00"
    _, no_marker = _payload(None)                               # "Last 14 days"
    assert {n["id"] for n in no_marker["nodes"] if n["is_new"]} == {NEW_IN_P, IN_Q}
    assert no_marker["meta"]["since"] is None


def test_created_at_is_iso_utc():
    _, p = _payload(None)
    by_id = {n["id"]: n for n in p["nodes"]}
    assert by_id[NEW_IN_P]["created_at"] == "2026-09-29T00:00:00+00:00"


def test_quiet_means_unchanged_for_fourteen_days_and_at_most_one_edge():
    _, p = _payload(None)
    quiet = {n["id"] for n in p["nodes"] if n["quiet"]}
    # QUIET: old, 0 edges. OLD_IN_P: old, but 2 edges. Q: old, 1 edge.
    assert quiet == {QUIET, Q}


def test_meta_projects_count_members_in_the_payload():
    _, p = _payload(NOW - timedelta(days=2))
    assert p["meta"]["projects"] == [
        {"id": P, "title": "t-01", "pj_idx": project_color_idx(P),
         "has_new": True, "node_count": 3},
        {"id": Q, "title": "t-02", "pj_idx": project_color_idx(Q),
         "has_new": False, "node_count": 2},
    ]


def test_empty_payload():
    p = add_pulse_fields(build_graph_payload([], [], None), [], proj_of=_membership(),
                        since=None, now=NOW)
    assert p["nodes"] == [] and p["meta"]["projects"] == [] and p["meta"]["since"] is None
