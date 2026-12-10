"""F040 — canonicalize_scope (ADR 2026-07-02 „Token-Scopes sind kanonisch").

The helper maps each scope entry through resolve_label: layer 1/2 hits (key
collision, alias) become the canonical value, layer 3/4 (near match, unknown)
stay verbatim with a hint. It must never turn a restricted list into an
unrestricted one: every path reads [] like None as "no restriction" (task
16950805). The mint maps [] to None; the backfill leaves a stored [] alone
and reports it for review.
"""
from __future__ import annotations

import pytest

from ocellio.auth.scope import Scope
from ocellio.auth.scope_canon import (
    InvalidScopeValue,
    canonicalize_scope,
    canonicalize_value,
)
from ocellio.canon.registry import register_value


async def test_maps_case_separator_variant(pool):
    async with pool.acquire() as conn:
        await register_value(conn, "context", "acme-labs")
        scope, hints = await canonicalize_scope(
            conn, Scope(permission="write", contexts=["ACME Labs"]))
    assert scope.contexts == ["acme-labs"]
    assert scope.kinds is None
    assert scope.permission == "write"
    assert [(h.field, h.surface, h.kind, h.suggestion) for h in hints] == [
        ("context", "ACME Labs", "auto_mapped", "acme-labs")]


async def test_alias_maps_to_canonical(pool):
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO label_aliases (scope, surface_form, canonical) "
            "VALUES ('context', 'private', 'privat')")
        scope, hints = await canonicalize_scope(
            conn, Scope(permission="read", contexts=["private"]))
    assert scope.contexts == ["privat"]
    assert [h.kind for h in hints] == ["auto_mapped"]


async def test_dedups_collisions_preserving_order(pool):
    async with pool.acquire() as conn:
        await register_value(conn, "context", "acme-labs")
        await register_value(conn, "context", "dev")
        scope, _ = await canonicalize_scope(
            conn, Scope(permission="write",
                        contexts=["ACME Labs", "dev", "acme-labs", "Dev"]))
    assert scope.contexts == ["acme-labs", "dev"]


async def test_unknown_value_kept_verbatim_without_side_effect(pool):
    async with pool.acquire() as conn:
        keys_before = await conn.fetchval("SELECT count(*) FROM canonical_keys")
        ctx_before = await conn.fetchval("SELECT count(*) FROM contexts")
        scope, hints = await canonicalize_scope(
            conn, Scope(permission="write", contexts=["brand-new"],
                        kinds=["gadget"]))
        keys_after = await conn.fetchval("SELECT count(*) FROM canonical_keys")
        ctx_after = await conn.fetchval("SELECT count(*) FROM contexts")
    assert scope.contexts == ["brand-new"]
    assert scope.kinds == ["gadget"]
    # Unknown values are reported for both fields, not only for contexts —
    # the admin minting the token must see that neither exists yet.
    assert [(h.field, h.kind) for h in hints] == [
        ("context", "new_value"), ("kind", "new_value")]
    assert (keys_after, ctx_after) == (keys_before, ctx_before)


async def test_near_match_stays_verbatim_with_suggestion(pool):
    async with pool.acquire() as conn:
        await register_value(conn, "kind", "concept")
        scope, hints = await canonicalize_scope(
            conn, Scope(permission="read", kinds=["concepts"]))
    assert scope.kinds == ["concepts"]
    assert [(h.kind, h.suggestion) for h in hints] == [("near_match", "concept")]


async def test_kinds_use_kind_namespace(pool):
    """A context 'decision' must not canonicalize a kind entry and vice versa."""
    async with pool.acquire() as conn:
        await register_value(conn, "kind", "decision")
        await register_value(conn, "context", "Decisions")
        scope, _ = await canonicalize_scope(
            conn, Scope(permission="read", kinds=["Decision", "decision"]))
    assert scope.kinds == ["decision"]
    assert scope.contexts is None


async def test_surrounding_whitespace_is_stripped(pool):
    async with pool.acquire() as conn:
        await register_value(conn, "context", "dev")
        scope, _ = await canonicalize_scope(
            conn, Scope(permission="write", contexts=[" dev ", "neu  "]))
    assert scope.contexts == ["dev", "neu"]


async def test_empty_list_becomes_none_and_none_stays_none(pool):
    async with pool.acquire() as conn:
        empty, hints_empty = await canonicalize_scope(
            conn, Scope(permission="write", contexts=[], kinds=[]))
        none, hints_none = await canonicalize_scope(
            conn, Scope(permission="admin"))
    assert (empty.contexts, empty.kinds) == (None, None)
    assert (none.contexts, none.kinds, none.permission) == (None, None, "admin")
    assert hints_empty == [] and hints_none == []


@pytest.mark.parametrize("bad", [[""], ["   "], ["dev", ""], ["\t"], ["dev", None]])
async def test_blank_entry_is_rejected_never_dropped(pool, bad):
    """Dropping a blank entry could shrink ['']/['  '] to [] — which means
    UNRESTRICTED. A blank entry is therefore an error, never silently removed.
    A NULL element (stored arrays, manual SQL) counts as blank."""
    async with pool.acquire() as conn:
        with pytest.raises(InvalidScopeValue):
            await canonicalize_scope(conn, Scope(permission="write", contexts=bad))
        with pytest.raises(InvalidScopeValue):
            await canonicalize_scope(conn, Scope(permission="write", kinds=bad))


async def test_invalid_scope_value_is_a_value_error():
    assert issubclass(InvalidScopeValue, ValueError)


async def test_canonicalize_value_single(pool):
    async with pool.acquire() as conn:
        await register_value(conn, "context", "acme-labs")
        value, hints = await canonicalize_value(conn, "context", " ACME Labs ")
        with pytest.raises(InvalidScopeValue):
            await canonicalize_value(conn, "context", "  ")
        with pytest.raises(InvalidScopeValue):
            await canonicalize_value(conn, "context", None)
    assert value == "acme-labs"
    assert [h.kind for h in hints] == ["auto_mapped"]
