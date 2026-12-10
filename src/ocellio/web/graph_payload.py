"""Pure builder for the /api/graph payload (S4 §5). No DB, no I/O.

Ported from v1 graph_payload.ts. Caller secret-filters + scope-filters nodes
BEFORE calling, so any edge touching an excluded node is naturally dropped.
Puls v3 (B7) adds node fields on top via add_pulse_fields (and, in ego mode,
add_focus_cross), edge fields and the time-travel edges via add_edge_fields
(a47) — the v1 fields and their values stay untouched.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from ocellio.web import timefmt
from ocellio.web.project_sets import ProjectMembership
from ocellio.web.pulse_data import project_color_idx, window_start


def build_graph_payload(
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    context: str | None = None,
) -> dict[str, Any]:
    """Build {nodes, edges, meta} from visible nodes + active edges.

    nodes: dicts with id, title, kind, context (already secret/scope filtered).
    edges: active edges with id, src_id, dst_id, label (valid_to IS NULL).
    Only edges whose BOTH endpoints are visible are kept; the rest increment
    meta.dropped_edges. edge_count is undirected; orphan = edge_count == 0.
    """
    id_set = {n["id"] for n in nodes}

    dropped = 0
    out_edges: list[dict[str, Any]] = []
    for e in edges:
        if e["src_id"] in id_set and e["dst_id"] in id_set:
            out_edges.append({
                "id": e["id"],
                "source": e["src_id"],
                "target": e["dst_id"],
                "relation": e["label"],
            })
        else:
            dropped += 1

    count_by_node: dict[str, int] = {}
    for e in out_edges:
        count_by_node[e["source"]] = count_by_node.get(e["source"], 0) + 1
        count_by_node[e["target"]] = count_by_node.get(e["target"], 0) + 1

    out_nodes: list[dict[str, Any]] = []
    for n in nodes:
        c = count_by_node.get(n["id"], 0)
        out_nodes.append({
            "id": n["id"],
            "title": n["title"],
            "kind": n.get("kind"),
            "context": n["context"],
            "edge_count": c,
            "is_orphan": c == 0,
        })

    orphan_count = sum(1 for n in out_nodes if n["is_orphan"])

    return {
        "nodes": out_nodes,
        "edges": out_edges,
        "meta": {
            "total_entities": len(out_nodes),
            "total_edges": len(out_edges),
            "orphan_count": orphan_count,
            "context": context,
            "dropped_edges": dropped,
        },
    }


# ---- Puls v3 B7 (a40): additive node fields ---------------------------------
# Quiet = unchanged for 14 days AND at most one visible edge (the graph draws
# such nodes small and without a label). The degree is the one INSIDE this
# payload (edge_count): in ego mode a leaf neighbour has degree 1 however
# connected it really is, and the global path is capped by ?limit — only the
# full graph (a46) reads quiet.
_QUIET_AFTER = timedelta(days=14)


def _display_project(node_id: str,
                     proj_of: ProjectMembership) -> tuple[str, str] | None:
    """A project node is its own project — a sub-project too, although the
    feed and the cross rule count it towards its parent (Spec §5.6: the hub
    is filled in its own colour, hulls stay flat). Other nodes: home()."""
    title = proj_of.titles.get(node_id)
    if title is not None:
        return node_id, title
    return proj_of.home(node_id)


def add_pulse_fields(payload: dict[str, Any], nodes: list[dict[str, Any]], *,
                    proj_of: ProjectMembership, since: datetime | None,
                    now: datetime) -> dict[str, Any]:
    """Extend a build_graph_payload result in place (Puls v3 B7, node fields
    in a40); no v1 field changes.

    Nodes: project_id/pj_idx (display project; a project node, a sub-project
    too, is its own), created_at (ISO, UTC), is_new (created after the
    effective marker `since`; without a marker: within the last 14 days, same
    as the pulse counters), quiet (updated_at older than 14 days and
    edge_count <= 1 — the degree within this payload, see _QUIET_AFTER);
    since a47 created_label (timefmt date for the graph panel).
    `nodes` are the input nodes carrying created_at/updated_at.

    meta: projects = projects with nodes in this payload {id, title, pj_idx,
    has_new, node_count} (node_count desc, then title); since (ISO, or None
    for "last 14 days")."""
    times = {n["id"]: (n["created_at"], n["updated_at"]) for n in nodes}
    cutoff = window_start(since, now)
    projects: dict[str, dict[str, Any]] = {}
    for n in payload["nodes"]:
        created, updated = times[n["id"]]
        home = _display_project(n["id"], proj_of)
        pid = home[0] if home else None
        n["project_id"] = pid
        n["pj_idx"] = project_color_idx(pid) if pid else None
        n["created_at"] = timefmt.iso(created)
        n["created_label"] = timefmt.fmt_date(created, now=now)   # a47, graph panel
        n["is_new"] = created > cutoff
        n["quiet"] = updated < now - _QUIET_AFTER and n["edge_count"] <= 1
        if home:
            p = projects.setdefault(pid, {"id": pid, "title": home[1],
                                          "pj_idx": n["pj_idx"],
                                          "has_new": False, "node_count": 0})
            p["node_count"] += 1
            p["has_new"] = p["has_new"] or n["is_new"]
    payload["meta"]["projects"] = sorted(
        projects.values(), key=lambda p: (-p["node_count"], p["title"]))
    payload["meta"]["since"] = timefmt.iso(since) if since is not None else None
    return payload


def add_focus_cross(payload: dict[str, Any], focus: str, *,
                    proj_of: ProjectMembership) -> dict[str, Any]:
    """Ego mode only (Puls v3 B10, review a41): every node gets
    cross_to_focus = ADR N5 between the focus and that node — project sets
    disjoint, a sub-project counting towards its parent. The feed expander
    marks cross neighbours from this flag alone; comparing display projects
    on the client would call a neighbour cross that shares the item's project
    but was last updated in another one. `proj_of` must carry the full sets
    of the focus and its neighbours (ego_membership.ego_membership does)."""
    for n in payload["nodes"]:
        n["cross_to_focus"] = proj_of.is_cross(focus, n["id"])
    return payload


# ---- Puls v3 B7 (a47): additive edge fields + time-travel scope -------------
def _edge_fields(e: dict[str, Any], *, proj_of: ProjectMembership,
                 cutoff: datetime) -> dict[str, Any]:
    return {"created_at": timefmt.iso(e["created_at"]),
            "is_new": e["created_at"] > cutoff,
            "cross": proj_of.is_cross(e["src_id"], e["dst_id"]),
            "valid_from": timefmt.iso(e["valid_from"]),
            "valid_to": timefmt.iso(e["valid_to"]) if e["valid_to"] is not None else None}


def append_nodes(payload: dict[str, Any], extra: list[dict[str, Any]]) -> dict[str, Any]:
    """Ego mode with ?timeline=1 (review a47): append the nodes reachable only
    over edges of the time-travel window (former neighbours) with the v1
    node fields. They are not part of the graph of "now": edge_count 0
    (is_orphan follows it), and no meta count changes — like the edges
    add_edge_fields appends. Inputs as for build_graph_payload (secret-free:
    the ego BFS never adds a secret)."""
    for n in extra:
        payload["nodes"].append({"id": n["id"], "title": n["title"], "kind": n.get("kind"),
                                 "context": n["context"], "edge_count": 0, "is_orphan": True})
    return payload


def add_edge_fields(payload: dict[str, Any], edges: list[dict[str, Any]], *,
                    proj_of: ProjectMembership, since: datetime | None,
                    now: datetime,
                    extra: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Extend a build_graph_payload result in place (Puls v3 B7, edge fields in
    a47); no v1 field or count changes.

    Every payload edge gets created_at/valid_from/valid_to (ISO, UTC;
    valid_to None while the edge runs), is_new (created after the effective
    marker, same window as the node field) and cross (ADR N5 between its
    ends). `edges` are the input rows (with those timestamps) the payload was
    built from.

    `extra` (``?timeline=1``): the edges of the time-travel window — globally
    the ones ended in it (graph_timeline.ended_edges), in ego mode every
    window edge among the nodes (graph_timeline.window_edges) — are appended
    with the same fields when BOTH ends are payload nodes and the edge is not
    in the payload yet; the secret/status/context filter of the node set
    applies unchanged. They touch no v1 field: edge_count, orphan and the
    meta counts describe the current graph ("jetzt" filters valid_to IS
    NULL on the client)."""
    cutoff = window_start(since, now)
    rows = {e["id"]: e for e in edges}
    for out in payload["edges"]:
        out.update(_edge_fields(rows[out["id"]], proj_of=proj_of, cutoff=cutoff))
    if extra:
        node_ids = {n["id"] for n in payload["nodes"]}
        have = set(rows)
        for e in extra:
            if e["id"] in have or e["src_id"] not in node_ids or e["dst_id"] not in node_ids:
                continue
            payload["edges"].append({"id": e["id"], "source": e["src_id"],
                                     "target": e["dst_id"], "relation": e["label"],
                                     **_edge_fields(e, proj_of=proj_of, cutoff=cutoff)})
    return payload
