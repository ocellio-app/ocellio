"""AO2 (ADR-AO 06aef45b §3.2): effective_scope as a table.

permission = min(token, role, ceilings); contexts/kinds = intersection;
NULL/empty = no limit; empty intersection = denied, never "everything".
"""
import pytest

from ocellio.auth.effective import EffectiveDenied, effective_scope
from ocellio.auth.scope import Scope


def H(**kw):
    base = {"principal_type": "human", "is_admin": False, "is_active": True,
            "ceiling_permission": None, "ceiling_contexts": None, "ceiling_kinds": None}
    return {**base, **kw}


def A(**kw):
    return H(principal_type="agent", **kw)


T = Scope


@pytest.mark.parametrize("token, principal, owner, want", [
    # humans: the role caps admin
    (T("admin"), H(is_admin=True), None, T("admin")),
    (T("admin"), H(), None, T("write")),
    (T("write"), H(is_admin=True), None, T("write")),
    (T("read"), H(is_admin=True), None, T("read")),
    # human ceiling
    (T("admin"), H(is_admin=True, ceiling_permission="read"), None, T("read")),
    (T("write"), H(ceiling_contexts=["dev"]), None, T("write", contexts=["dev"])),
    (T("write", contexts=["dev", "privat"]), H(ceiling_contexts=["dev", "musik"]), None,
     T("write", contexts=["dev"])),
    (T("write", kinds=[]), H(ceiling_kinds=["task"]), None, T("write", kinds=["task"])),
    # agents: never above write (E1), even under an admin owner with admin token
    (T("admin"), A(), H(is_admin=True), T("write")),
    (T("read"), A(), H(is_admin=True), T("read")),
    # owner ceiling caps the agent (E4 "gedeckelt")
    (T("write"), A(), H(ceiling_permission="read"), T("read")),
    (T("write", contexts=["dev"]), A(ceiling_contexts=["dev", "privat"]),
     H(ceiling_contexts=["dev", "acme-labs"]), T("write", contexts=["dev"])),
    (T("write"), A(ceiling_kinds=["task", "note"]), H(ceiling_kinds=["note"]),
     T("write", kinds=["note"])),
    # owner's own ceiling only applies to its agents, not to humans without owner
    (T("write"), H(), None, T("write")),
])
def test_effective_scope_table(token, principal, owner, want):
    assert effective_scope(token, principal, owner) == want


@pytest.mark.parametrize("token, principal, owner, code", [
    (T("write"), H(is_active=False), None, "principal_inactive"),
    (T("write"), A(is_active=False), H(), "principal_inactive"),
    (T("write"), A(), H(is_active=False), "owner_inactive"),
    (T("write"), A(), None, "owner_missing"),
    # disjoint limits: denied, never unrestricted
    (T("write", contexts=["privat"]), H(ceiling_contexts=["dev"]), None, "scope_empty"),
    (T("write"), A(ceiling_contexts=["dev"]), H(ceiling_contexts=["privat"]), "scope_empty"),
    (T("write", kinds=["secret"]), A(), H(ceiling_kinds=["note"]), "scope_empty"),
])
def test_effective_scope_denials(token, principal, owner, code):
    with pytest.raises(EffectiveDenied) as exc:
        effective_scope(token, principal, owner)
    assert exc.value.code == code


def test_result_never_contains_an_empty_list():
    """[] reads as "unrestricted" everywhere (task 16950805) — the clamp
    must never produce it."""
    out = effective_scope(T("write", contexts=[], kinds=[]), H(), None)
    assert out.contexts is None and out.kinds is None
