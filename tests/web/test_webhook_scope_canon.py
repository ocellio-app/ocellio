"""F040 — webhook sources are credentials with a scope, too.

create_source stores canonical scope_contexts/scope_kinds AND a canonical
target_context; the generic hook enforces the scope on the RESOLVED target
context (the value the node is persisted under), analog to save_entity.
"""
from __future__ import annotations

import pytest

from ocellio.auth import webhook_sources as ws
from ocellio.auth.csrf import CSRF_COOKIE
from ocellio.auth.scope import Scope
from ocellio.auth.scope_canon import InvalidScopeValue
from ocellio.auth.sessions import COOKIE_NAME
from ocellio.auth.tokens import generate_webhook_token, hash_token
from ocellio.canon.registry import register_value
from ocellio.ops import canonicalize_scopes


async def _register(pool, scope: str, value: str) -> None:
    async with pool.acquire() as conn:
        await register_value(conn, scope, value)


async def test_create_source_canonicalizes_scope_and_target_context(pool):
    await _register(pool, "context", "acme-labs")
    await _register(pool, "kind", "decision")
    async with pool.acquire() as conn:
        src, _ = await ws.create_source(
            conn, name="ci", slug="ci", type="generic",
            scope=Scope(permission="write", contexts=["ACME Labs", "acme-labs"],
                        kinds=["Decision"]),
            target_context=" ACME Labs ", created_by=None)
        row = await conn.fetchrow(
            "SELECT scope_contexts, scope_kinds, target_context FROM webhook_sources "
            "WHERE id=$1::uuid", src.id)
    assert src.scope.contexts == ["acme-labs"] and src.scope.kinds == ["decision"]
    assert src.target_context == "acme-labs"
    assert list(row["scope_contexts"]) == ["acme-labs"]
    assert list(row["scope_kinds"]) == ["decision"]
    assert row["target_context"] == "acme-labs"


@pytest.mark.parametrize("scope, target", [
    (Scope(permission="write", contexts=[" "]), "dev"),
    (Scope(permission="write", kinds=[""]), "dev"),
    (Scope(permission="write"), "   "),
])
async def test_create_source_blank_value_raises_and_writes_nothing(pool, scope, target):
    async with pool.acquire() as conn:
        with pytest.raises(InvalidScopeValue):
            await ws.create_source(conn, name="x", slug="x", type="generic",
                                   scope=scope, target_context=target, created_by=None)
        n = await conn.fetchval("SELECT count(*) FROM webhook_sources")
    assert n == 0


async def test_webhooks_form_canonicalizes_scope_and_target(
        pool, client_factory, seed_user, mint_session):
    tok = await mint_session(await seed_user(is_admin=True))
    await _register(pool, "context", "acme-labs")
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post("/webhooks/create", data={
            "csrf_token": "t", "name": "CI", "permission": "write",
            "target_context": "ACME Labs", "scope_contexts": ["ACME Labs"]})
    assert r.status_code == 303
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT scope_contexts, target_context FROM webhook_sources")
    assert list(row["scope_contexts"]) == ["acme-labs"]
    assert row["target_context"] == "acme-labs"


async def test_webhooks_form_blank_scope_value_creates_nothing(
        pool, client_factory, seed_user, mint_session):
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post("/webhooks/create", data={
            "csrf_token": "t", "name": "CI", "permission": "write",
            "target_context": "dev", "scope_kinds": [" "]})
    assert r.status_code == 303
    assert "ocellio_flash" in r.headers.get("set-cookie", "")
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM webhook_sources") == 0


async def _legacy_source(pool, *, contexts: list[str], target: str) -> str:
    """A row as it could exist before F040 (written past create_source)."""
    token = generate_webhook_token()
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO webhook_sources
                 (name, slug, type, secret_hash, scope_permission, scope_contexts,
                  target_context)
               VALUES ('legacy', 'legacy', 'generic', $1, 'write', $2, $3)""",
            hash_token(token), contexts, target)
    return token


async def test_generic_hook_resolved_target_in_scope_is_allowed(pool, client_factory):
    """A surface target_context that resolves into the canonical scope may write;
    the raw check rejected it although the node lands in 'acme-labs'."""
    await _register(pool, "context", "acme-labs")
    token = await _legacy_source(pool, contexts=["acme-labs"], target="ACME Labs")
    async with client_factory() as c:
        r = await c.post("/hooks/generic", headers={"Authorization": f"Bearer {token}"},
                         json={"kind": "note", "title": "from ci"})
    assert r.status_code == 200, r.text
    async with pool.acquire() as conn:
        ctx = await conn.fetchval("SELECT context FROM nodes WHERE title='from ci'")
    assert ctx == "acme-labs"


async def test_generic_hook_alias_redirect_after_create_denied(pool, client_factory):
    """M3 for webhooks: target and scope match verbatim ('sneaky'), but an alias
    created afterwards resolves the target to 'prod' — outside the scope. Also
    after the next start: its backfill only reports the redirect (scope and
    target_context stay 'sneaky'); applying it needs a human."""
    async with pool.acquire() as conn:
        _, token = await ws.create_source(
            conn, name="s", slug="s", type="generic",
            scope=Scope(permission="write", contexts=["sneaky"]),
            target_context="sneaky", created_by=None)
        await conn.execute(
            "INSERT INTO label_aliases (scope, surface_form, canonical) "
            "VALUES ('context', 'sneaky', 'prod')")
    await canonicalize_scopes.run(pool, apply=True)  # the next app start
    async with client_factory() as c:
        r = await c.post("/hooks/generic", headers={"Authorization": f"Bearer {token}"},
                         json={"kind": "note", "title": "redirected"})
    assert r.status_code == 403, r.text
    # The denial names the source's own target, never the alias target.
    assert '"prod"' not in r.json()["detail"]
    assert '"sneaky"' in r.json()["detail"]
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM nodes") == 0
