"""Project sets per node and the definition of "cross" (Puls v3 B2, ADR N5).

An edge is cross if the project sets of both ends do not
overlap. A node's set: the active projects it attaches to via an
active ``part_of`` edge, plus their parent projects (exactly one level —
a sub-project counts towards its parent project, parent ↔ child is never cross).
A project node also belongs to itself. Nodes without a project are never
cross: "between projects" needs a project at both ends.

Pure functions without DB. ``index_from_rows`` filters the raw rows against
secrets (guardrail in Python, never as an SQL predicate) and calls
``build_membership``. Ids are carried as ``str`` — callers pass
asyncpg UUIDs or strings.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ocellio.auth.scope import is_secret_kind


@dataclass(frozen=True, eq=False)
class ProjectMembership:
    """``primary``: node → (project id, title) of the most recently updated
    project (the feed's single assignment, unchanged since S5-A).
    ``sets``: node → project set for the cross rule. ``titles``: all
    active, visible projects. ``direct``: node → projects of its
    active ``part_of`` edges, without parents and without itself (the
    members that the project page counts; Knowledge ``?projekt=``). Copyable and
    picklable (travels with ``ResolvedEvents``)."""

    primary: dict[str, tuple[str, str]]
    sets: dict[str, frozenset[str]]
    titles: dict[str, str]
    direct: dict[str, frozenset[str]] = field(default_factory=dict)

    def projects_of(self, node_id: Any) -> frozenset[str]:
        return self.sets.get(str(node_id), frozenset())

    def home(self, node_id: Any) -> tuple[str, str] | None:
        """Display project of a node: ``primary``, otherwise — for a
        project node without parents — the project itself."""
        key = str(node_id)
        if key in self.primary:
            return self.primary[key]
        if key in self.titles:
            return key, self.titles[key]
        return None

    def is_cross(self, a: Any, b: Any) -> bool:
        sa, sb = self.projects_of(a), self.projects_of(b)
        return bool(sa) and bool(sb) and sa.isdisjoint(sb)


def build_membership(visible: Mapping[Any, Mapping[str, Any]],
                     projects: Mapping[Any, Mapping[str, Any]],
                     part_of: Iterable[Mapping[str, Any]]) -> ProjectMembership:
    """``visible``: visible nodes id → row; ``projects``: active, visible
    project nodes id → row (``title``, ``updated_at``); ``part_of``: active
    ``part_of`` edges (``src_id``, ``dst_id``). Edges to non-projects or
    from invisible nodes do not count."""
    vis = {str(k) for k in visible}
    proj = {str(k): row for k, row in projects.items()}
    direct: dict[str, set[str]] = {}
    primary: dict[str, tuple[str, str]] = {}
    for e in part_of:
        src, dst = str(e["src_id"]), str(e["dst_id"])
        p = proj.get(dst)
        if p is None or src not in vis:
            continue
        direct.setdefault(src, set()).add(dst)
        # Tie-break as before: with equal updated_at the first edge wins.
        cur = primary.get(src)
        if cur is None or p["updated_at"] > proj[cur[0]]["updated_at"]:
            primary[src] = (dst, p["title"])
    sets: dict[str, frozenset[str]] = {}
    for node in vis:
        base = set(direct.get(node, ()))
        if node in proj:
            base.add(node)
        full = set(base)
        for p_id in base:
            full |= direct.get(p_id, set())
        if full:
            sets[node] = frozenset(full)
    return ProjectMembership(primary=primary, sets=sets,
                             titles={k: row["title"] for k, row in proj.items()},
                             direct={k: frozenset(v) for k, v in direct.items()})


def index_from_rows(node_rows: Iterable[Mapping[str, Any]],
                    part_of: Iterable[Mapping[str, Any]],
                    ) -> tuple[ProjectMembership, dict, dict]:
    """(assignment, visible nodes id → row, active project nodes id → row)
    from raw rows (``id``, ``kind``, ``title``, ``status``, ``updated_at``).
    The secret guardrail sits here (is_secret_kind in Python): the global
    path (all nodes) and the ego path (only the nodes of the response and their
    projects) filter the same way."""
    visible = {r["id"]: r for r in node_rows if not is_secret_kind(r["kind"])}
    projects = {nid: r for nid, r in visible.items()
                if r["kind"] == "project" and r["status"] == "active"}
    return build_membership(visible, projects, part_of), visible, projects


def touches_project(target_refs: Iterable[Any], members: set[str]) -> bool:
    """A proposal belongs to a project as soon as one of its targets is a member
    (sub-project members count towards the parent project, ADR N5) — the same
    rule for the "Decisions" card of the project page and its target
    ``/proposals?projekt=`` (sign-off a43, question 2); the triage applies it in
    SQL before the limit (``target_refs && members``, curator.proposals)."""
    return any(str(ref) in members for ref in target_refs)
