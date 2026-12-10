"""Unit tests for ocellio.mcp.enforcement.node_visible — the get_entity gate
(secret for a non-admin, context, kind) as a predicate. It decides whether an
idempotent replay or a curator proposal may show a node the caller did not
name itself (task 16950805). Pure: no DB, no network.

Kept out of test_enforcement.py (already > 700 lines).
"""
from __future__ import annotations

import pytest

from ocellio.auth.scope import Scope
from ocellio.mcp.enforcement import node_visible

SCOPED = Scope(permission="write", contexts=["dev"], kinds=["note"])


def test_inside_context_and_kind_is_visible() -> None:
    assert node_visible(SCOPED, "note", "dev") is True


def test_foreign_context_is_hidden() -> None:
    assert node_visible(SCOPED, "note", "privat") is False


def test_foreign_kind_is_hidden() -> None:
    assert node_visible(SCOPED, "decision", "dev") is False


@pytest.mark.parametrize("contexts,kinds", [(None, None), ([], [])],
                         ids=["none", "empty-list"])
def test_unrestricted_scope_sees_every_non_secret(contexts: list[str] | None,
                                                   kinds: list[str] | None) -> None:
    scope = Scope(permission="write", contexts=contexts, kinds=kinds)
    assert node_visible(scope, "decision", "privat") is True
    assert node_visible(scope, None, "privat") is True


def test_secret_is_hidden_from_non_admin() -> None:
    assert node_visible(Scope(permission="write"), "secret", "dev") is False


def test_secret_is_visible_to_admin() -> None:
    assert node_visible(Scope(permission="admin"), "secret", "dev") is True
