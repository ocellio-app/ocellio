"""F040 — ADR 2026-07-02 "Token-Scopes sind kanonisch", end to end over MCP.

Invariant under test: a token carries canonical context/kind names, and a
request is judged by the RESOLVED canonical value — every surface form that
resolves into the scope is allowed, a surface that resolves out of it is not.

M3 (alias redirect after the mint) is checked after a start backfill run:
the start run reports such a redirect but does not apply it, so the guarantee
holds across restarts; applying it needs a human (--apply-redirects).

Kept out of test_write_tools.py (already > 700 lines); the call helpers come
from _mcp_helpers.py instead of being copied.
"""
from __future__ import annotations

import pytest

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token
from ocellio.ops import canonicalize_scopes
from _mcp_helpers import call_tool as _call


@pytest.fixture
async def admin_token(pool) -> str:
    plaintext = generate_personal_token()
    await ensure_admin(pool, hash_token(plaintext))
    return plaintext


async def _mint(pool, *, contexts: list[str] | None = None,
                kinds: list[str] | None = None) -> str:
    """Mint a write token through the production path (create_personal_token)."""
    async with pool.acquire() as conn:
        user_id = await conn.fetchval("SELECT id FROM users ORDER BY created_at LIMIT 1")
        plaintext = generate_personal_token()
        await create_personal_token(
            conn, user_id=str(user_id), token_hash=hash_token(plaintext),
            scope=Scope(permission="write", contexts=contexts, kinds=kinds),
            label="f040")
    return plaintext


async def _alias_then_restart(pool, surface: str, canonical: str) -> None:
    """A context alias confirmed after the mint, then the next app start
    (which runs the scope backfill with apply=True)."""
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO label_aliases (scope, surface_form, canonical) "
            "VALUES ('context', $1, $2)", surface, canonical)
    await canonicalize_scopes.run(pool, apply=True)


async def test_surface_variant_minted_token_reads_and_writes_canonical_context(
        pool, admin_token):
    """Before F040 the scope ['ACME Labs'] was stored verbatim: the token could
    neither read its own acme-labs node (not_found) nor write (permission_denied)."""
    seed = await _call(pool, admin_token, "save_entity",
                       {"title": "seed", "context": "acme-labs"})
    node_id = seed["node"]["id"]
    token = await _mint(pool, contexts=["ACME Labs"])

    got = await _call(pool, token, "get_entity", {"id": node_id})
    assert "error" not in got, got
    assert got["id"] == node_id and got["context"] == "acme-labs"

    saved = await _call(pool, token, "save_entity",
                        {"title": "mine", "context": "acme-labs"})
    assert "error" not in saved, saved
    assert saved["node"]["context"] == "acme-labs"


# ---------------------------------------------------------------------------
# Write boundary: only the RESOLVED value is enforced (raw pre-check removed)
# ---------------------------------------------------------------------------


async def test_canonical_scope_allows_surface_variant_context_write(pool, admin_token):
    await _call(pool, admin_token, "save_entity", {"title": "seed", "context": "acme-labs"})
    token = await _mint(pool, contexts=["acme-labs"])

    saved = await _call(pool, token, "save_entity",
                        {"title": "variant", "context": "ACME Labs"})
    assert "error" not in saved, saved
    assert saved["node"]["context"] == "acme-labs"


async def test_canonical_kind_scope_allows_surface_variant_kind_write(pool, admin_token):
    await _call(pool, admin_token, "save_entity",
                {"title": "seed", "context": "dev", "kind": "decision"})
    token = await _mint(pool, kinds=["decision"])

    saved = await _call(pool, token, "save_entity",
                        {"title": "ADR", "context": "dev", "kind": "Decision"})
    assert "error" not in saved, saved
    assert saved["node"]["kind"] == "decision"


async def test_link_entities_surface_variant_context_allowed(pool, admin_token):
    a = await _call(pool, admin_token, "save_entity", {"title": "A", "context": "acme-labs"})
    b = await _call(pool, admin_token, "save_entity", {"title": "B", "context": "acme-labs"})
    token = await _mint(pool, contexts=["acme-labs"])

    linked = await _call(pool, token, "link_entities", {
        "src_id": a["node"]["id"], "dst_id": b["node"]["id"],
        "label": "relates_to", "context": "ACME Labs"})
    assert "error" not in linked, linked
    assert linked["edge"]["context"] == "acme-labs"


async def test_save_entity_context_alias_out_of_scope_denied(pool, admin_token):
    """M3 guard for save_entity (moved here from test_write_tools.py): the
    context arg matches the token's scope entry verbatim, but an alias created
    after the mint resolves it to a DIFFERENT, out-of-scope canonical context.
    The RESOLVED value (what gets persisted) is enforced — also after the next
    start, whose backfill only reports the redirect.

    The token is minted BEFORE the alias exists: the mint canonicalizes the
    scope, so an alias that already existed would turn the entry into 'prod'
    up front (a human minting sees that as auto_mapped)."""
    token = await _mint(pool, contexts=["sneaky"])
    await _alias_then_restart(pool, "sneaky", "prod")

    saved = await _call(pool, token, "save_entity", {"title": "X", "context": "sneaky"})
    assert saved.get("error", {}).get("domain_code") == "permission_denied", saved


async def test_link_entities_alias_redirect_after_mint_denied(pool, admin_token):
    """M3 guard for link_entities: the edge context arg matches a scope entry
    verbatim, but resolves (alias created after the mint) out of the scope —
    denied, also after the next start (the backfill only reports redirects)."""
    a = await _call(pool, admin_token, "save_entity", {"title": "A", "context": "dev"})
    b = await _call(pool, admin_token, "save_entity", {"title": "B", "context": "dev"})
    token = await _mint(pool, contexts=["dev", "sneaky"])
    await _alias_then_restart(pool, "sneaky", "prod")

    linked = await _call(pool, token, "link_entities", {
        "src_id": a["node"]["id"], "dst_id": b["node"]["id"],
        "label": "relates_to", "context": "sneaky"})
    assert linked.get("error", {}).get("domain_code") == "permission_denied", linked


@pytest.mark.parametrize("kind", ["Secret", "SECRET"])
async def test_secret_gate_still_checks_raw_kind(pool, admin_token, kind):
    """The raw secret gate stays: a non-admin write token may not even ask for
    a secret-looking kind, independent of what it resolves to. 'Secret'
    resolves to 'note' here (alias, no 'secret' registered), so the check on
    the resolved value lets it through — only the raw gate denies it. 'SECRET'
    (no alias) is denied by both."""
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO label_aliases (scope, surface_form, canonical) "
            "VALUES ('kind', 'Secret', 'note')")
    token = await _mint(pool)
    saved = await _call(pool, token, "save_entity",
                        {"title": "pw", "context": "dev", "kind": kind})
    assert saved.get("error", {}).get("domain_code") == "permission_denied", saved
