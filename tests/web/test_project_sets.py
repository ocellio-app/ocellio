"""Pulse v3 B2 (ADR N5): project sets per node and the definition of "cross".

An edge is cross if the project sets of both ends do not
overlap. A sub-project also counts (one level) towards its parent
project; a project node belongs to itself. Pure functions, no DB."""
from __future__ import annotations

import copy
import pickle
from datetime import datetime, timedelta, timezone
from uuid import UUID

from ocellio.web.project_sets import ProjectMembership, build_membership

T0 = datetime(2026, 9, 1, tzinfo=timezone.utc)


def _u(n: int) -> UUID:
    return UUID(int=n)


def _row(nid: UUID, kind: str, title: str, *, age_days: int = 0) -> dict:
    return {"id": nid, "kind": kind, "title": title, "status": "active",
            "updated_at": T0 - timedelta(days=age_days)}


# Topology: Q ⊃ P ⊃ S1, S2 (sub-projects), B standalone.
Q, P, S1, S2, B = _u(1), _u(2), _u(3), _u(4), _u(5)
IN_S1, IN_S2, IN_P, IN_Q, IN_B, BOTH, LOOSE = (_u(n) for n in range(10, 17))

_PROJECTS = {pid: _row(pid, "project", title, age_days=i)
             for i, (pid, title) in enumerate(
                 ((Q, "Q"), (P, "P"), (S1, "S1"), (S2, "S2"), (B, "B")))}
_NODES = {**_PROJECTS, **{nid: _row(nid, "task", str(nid))
                           for nid in (IN_S1, IN_S2, IN_P, IN_Q, IN_B, BOTH, LOOSE)}}
_PART_OF = [
    {"src_id": P, "dst_id": Q}, {"src_id": S1, "dst_id": P}, {"src_id": S2, "dst_id": P},
    {"src_id": IN_S1, "dst_id": S1}, {"src_id": IN_S2, "dst_id": S2},
    {"src_id": IN_P, "dst_id": P}, {"src_id": IN_Q, "dst_id": Q},
    {"src_id": IN_B, "dst_id": B},
    {"src_id": BOTH, "dst_id": P}, {"src_id": BOTH, "dst_id": B},
]


def _m() -> ProjectMembership:
    return build_membership(_NODES, _PROJECTS, _PART_OF)


def test_sets_include_parent_one_level_only():
    m = _m()
    assert m.projects_of(IN_S1) == {str(S1), str(P)}
    assert m.projects_of(IN_P) == {str(P), str(Q)}
    assert m.projects_of(IN_Q) == {str(Q)}
    assert m.projects_of(LOOSE) == frozenset()


def test_project_node_belongs_to_itself():
    m = _m()
    assert m.projects_of(B) == {str(B)}
    assert m.projects_of(S1) == {str(S1), str(P), str(Q)}


def test_cross_between_disjoint_projects():
    m = _m()
    assert m.is_cross(IN_S1, IN_B) is True
    assert m.is_cross(str(IN_B), str(IN_Q)) is True         # str and UUID alike


def test_parent_and_sub_project_are_not_cross():
    m = _m()
    assert m.is_cross(IN_S1, IN_P) is False
    assert m.is_cross(IN_P, IN_Q) is False
    assert m.is_cross(IN_S1, P) is False                     # child ↔ parent node


def test_shared_membership_is_not_cross():
    m = _m()
    assert m.is_cross(BOTH, IN_B) is False
    assert m.is_cross(BOTH, IN_P) is False


def test_siblings_share_the_parent_and_are_not_cross():
    """Reading of the ADR rule: both siblings count towards the same parent
    project — their sets overlap there."""
    assert _m().is_cross(IN_S1, IN_S2) is False


def test_only_one_level_grandparent_is_cross():
    assert _m().is_cross(IN_S1, IN_Q) is True


def test_orphan_end_is_never_cross():
    m = _m()
    assert m.is_cross(LOOSE, IN_B) is False
    assert m.is_cross(IN_B, LOOSE) is False


def test_edge_to_a_foreign_project_node_is_cross():
    m = _m()
    assert m.is_cross(IN_B, P) is True
    assert m.is_cross(IN_B, B) is False


def test_primary_is_the_most_recently_updated_project_and_home_falls_back():
    m = _m()
    # BOTH hangs on P (age 1) and B (age 4) → P is fresher.
    assert m.primary[str(BOTH)] == (str(P), "P")
    assert m.home(BOTH) == (str(P), "P")
    assert m.home(B) == (str(B), "B")                       # project without a parent: itself
    assert m.home(S1) == (str(P), "P")                      # project with a parent: primary
    assert m.home(LOOSE) is None


def test_secret_and_inactive_nodes_are_ignored():
    sec, arch_proj = _u(30), _u(31)
    nodes = {**_NODES, sec: _row(sec, "Se-cret", "S"),
             arch_proj: {**_row(arch_proj, "project", "Alt"), "status": "archived"}}
    projects = {k: v for k, v in _PROJECTS.items()}
    part_of = [*_PART_OF, {"src_id": sec, "dst_id": B},
               {"src_id": IN_B, "dst_id": arch_proj}]
    visible = {k: v for k, v in nodes.items() if v["kind"] != "Se-cret"}
    m = build_membership(visible, projects, part_of)
    assert m.projects_of(sec) == frozenset()
    assert m.projects_of(IN_B) == {str(B)}


def test_membership_survives_copy_and_pickle():
    """Round trip of the object itself (ResolvedEvents carries it, pattern a38)."""
    m = _m()
    for clone in (copy.copy(m), copy.deepcopy(m), pickle.loads(pickle.dumps(m))):
        assert clone.projects_of(IN_S1) == m.projects_of(IN_S1)
        assert clone.titles == m.titles
