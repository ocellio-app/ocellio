"""Audit F073 (WP-7): cross-layer duplicates merged — exactly one definition
per helper, the other modules import it."""
from __future__ import annotations

import pytest

from ocellio.web import kind_palette, ledger_data, pages


def test_kind_slug_has_one_definition():
    assert kind_palette.kind_slug("task") == "task"
    assert kind_palette.kind_slug("inbox_item") == "inbox_item"
    assert kind_palette.kind_slug("Se-cret 2") == "e-cret"
    assert kind_palette.kind_slug(None) == "concept"
    assert kind_palette.kind_slug("ÄÖÜ") == "concept"
    assert pages.kind_slug is kind_palette.kind_slug
    assert ledger_data.kind_slug is kind_palette.kind_slug


def test_as_dict_has_one_definition():
    from ocellio.core import merge, nodes, revert, rows
    from ocellio.curator import proposals

    payload = {"a": 1}
    assert rows.as_dict(payload) is payload
    assert rows.as_dict('{"a": 1}') == {"a": 1}
    assert merge.as_dict is rows.as_dict
    assert revert.as_dict is rows.as_dict
    assert proposals.as_dict is rows.as_dict
    assert nodes.as_dict is rows.as_dict
    assert not hasattr(nodes, "_props_as_dict")


def test_timing_safe_compare_has_one_definition():
    """The copy in auth/oauth.py had no caller; the one in
    oauth_routes.py stays, where all comparisons take place."""
    from ocellio.auth import oauth, oauth_routes

    assert not hasattr(oauth, "_timing_safe_str_equal")
    assert oauth_routes._timing_safe_str_equal("abc", "abc") is True
    assert oauth_routes._timing_safe_str_equal("abc", "abd") is False


_SECRET_SQL_N = ("NOT (n.kind IS NOT NULL AND "
                 "lower(regexp_replace(n.kind, '[^a-z0-9]', '', 'gi')) = 'secret')")


def test_not_secret_sql_keeps_the_exact_predicate():
    """Security-relevant literal: the central version produces, character for
    character, the previous predicate (with and without table alias)."""
    from ocellio.auth.scope import not_secret_sql

    assert not_secret_sql("n") == _SECRET_SQL_N
    assert not_secret_sql() == _SECRET_SQL_N.replace("n.kind", "kind")


def test_secret_sql_literal_lives_only_in_scope():
    """No module except auth/scope.py builds the secret predicate itself."""
    from pathlib import Path

    import ocellio

    root = Path(ocellio.__file__).parent
    hits = [str(p.relative_to(root)) for p in root.rglob("*.py")
            if "'[^a-z0-9]', '', 'gi')" in p.read_text(encoding="utf-8")]
    assert hits == ["auth/scope.py"]


@pytest.mark.asyncio
async def test_not_secret_sql_agrees_with_is_secret_kind(pool):
    from ocellio.auth.scope import is_secret_kind, not_secret_sql

    kinds = ["secret", "SECRET", "Se-cret", "sec ret", "secret!", "secrets",
             "concept", "", None]
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT kind FROM unnest($1::text[]) WITH ORDINALITY AS t(kind, i) "
            f"WHERE {not_secret_sql()} ORDER BY i", kinds)
    kept = [r["kind"] for r in rows]
    assert kept == [k for k in kinds if not is_secret_kind(k)]


@pytest.mark.asyncio
async def test_get_pool_has_one_definition():
    """One pool dependency for auth and web routers: an override in
    app.dependency_overrides takes effect everywhere alike. The copy in
    auth/oauth_routes.py remains open — the file has 925 lines and is only touched with its
    split (audit F039)."""
    from types import SimpleNamespace

    from ocellio.auth import routes, webauthn_routes
    from ocellio.db.deps import get_pool
    from ocellio.web import deps

    for module in (routes, webauthn_routes, deps):
        assert module.get_pool is get_pool, module.__name__
    marker = object()
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(pool=marker)))
    assert await get_pool(request) is marker
