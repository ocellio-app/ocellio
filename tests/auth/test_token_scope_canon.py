"""F040 — personal tokens are minted with canonical scopes.

create_personal_token is the single choke point for every pt_ creator (API,
self-service, admin, bootstrap, onboarding, reset), so the canonicalization
lives there; POST /auth/tokens additionally returns the resolve hints.
"""
from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.resolve import resolve_scope_from_token
from ocellio.auth.routes import get_pool, router
from ocellio.auth.scope import Scope
from ocellio.auth.scope_canon import InvalidScopeValue
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token, create_user
from ocellio.canon.registry import register_value


def _make_app(pool) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_pool] = lambda: pool
    return app


async def _admin_token(pool) -> str:
    plaintext = generate_personal_token()
    await ensure_admin(pool, hash_token(plaintext))
    return plaintext


async def _mint(pool, admin: str, body: dict) -> httpx.Response:
    transport = httpx.ASGITransport(app=_make_app(pool))  # type: ignore[arg-type]
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        return await c.post("/auth/tokens", json=body,
                            headers={"Authorization": f"Bearer {admin}"})


# ---------------------------------------------------------------------------
# create_personal_token
# ---------------------------------------------------------------------------


async def test_create_personal_token_stores_canonical_scope(pool):
    async with pool.acquire() as conn:
        await register_value(conn, "context", "acme-labs")
        await register_value(conn, "kind", "decision")
        user = await create_user(conn, name="Canon", is_admin=False)
        row = await create_personal_token(
            conn, user_id=user["id"], token_hash=hash_token(generate_personal_token()),
            scope=Scope(permission="write", contexts=["ACME Labs", "acme-labs"],
                        kinds=["Decision"]))
        stored = await conn.fetchrow(
            "SELECT scope_contexts, scope_kinds FROM personal_tokens WHERE id=$1::uuid",
            row["id"])
    assert list(stored["scope_contexts"]) == ["acme-labs"]
    assert list(stored["scope_kinds"]) == ["decision"]
    assert row["scope_contexts"] == ["acme-labs"]
    assert [(h["field"], h["surface"], h["kind"]) for h in row["scope_hints"]] == [
        ("context", "ACME Labs", "auto_mapped"), ("kind", "Decision", "auto_mapped")]


async def test_create_personal_token_blank_entry_raises_and_writes_nothing(pool):
    async with pool.acquire() as conn:
        user = await create_user(conn, name="Blank", is_admin=False)
        with pytest.raises(InvalidScopeValue):
            await create_personal_token(
                conn, user_id=user["id"],
                token_hash=hash_token(generate_personal_token()),
                scope=Scope(permission="write", contexts=["  "]))
        n = await conn.fetchval("SELECT count(*) FROM personal_tokens")
    assert n == 0


async def test_create_personal_token_empty_list_stored_as_null(pool):
    async with pool.acquire() as conn:
        user = await create_user(conn, name="Empty", is_admin=False)
        row = await create_personal_token(
            conn, user_id=user["id"], token_hash=hash_token(generate_personal_token()),
            scope=Scope(permission="read", contexts=[], kinds=[]))
    assert row["scope_contexts"] is None and row["scope_kinds"] is None
    assert row["scope_hints"] == []


# ---------------------------------------------------------------------------
# POST /auth/tokens
# ---------------------------------------------------------------------------


async def test_mint_canonicalizes_scope_and_returns_hints(pool):
    admin = await _admin_token(pool)
    async with pool.acquire() as conn:
        await register_value(conn, "context", "acme-labs")
    r = await _mint(pool, admin, {"permission": "write",
                                  "contexts": ["ACME Labs", "acme-labs"],
                                  "kinds": ["gadget"]})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["hints"] == [
        {"field": "context", "surface": "ACME Labs", "kind": "auto_mapped",
         "suggestion": "acme-labs"},
        {"field": "kind", "surface": "gadget", "kind": "new_value",
         "suggestion": None},
    ]
    async with pool.acquire() as conn:
        auth = await resolve_scope_from_token(conn, body["token"])
    assert auth is not None
    assert auth.scope.contexts == ["acme-labs"]
    assert auth.scope.kinds == ["gadget"]


async def test_mint_canonical_scope_has_no_hints(pool):
    admin = await _admin_token(pool)
    async with pool.acquire() as conn:
        await register_value(conn, "context", "dev")
    r = await _mint(pool, admin, {"permission": "read", "contexts": ["dev"]})
    assert r.status_code == 201
    assert r.json()["hints"] == []


@pytest.mark.parametrize("field", ["contexts", "kinds"])
async def test_mint_blank_scope_entry_is_422(pool, field):
    admin = await _admin_token(pool)
    r = await _mint(pool, admin, {"permission": "write", field: ["dev", " "]})
    assert r.status_code == 422, r.text
    async with pool.acquire() as conn:
        n = await conn.fetchval("SELECT count(*) FROM personal_tokens")
    assert n == 1  # only the bootstrap admin token — nothing minted


def test_hint_kind_is_documented_as_an_enum():
    """ScopeHint.kind has three values; the OpenAPI schema lists them."""
    app = FastAPI()
    app.include_router(router)
    schema = app.openapi()["components"]["schemas"]["ScopeHint"]
    assert schema["properties"]["kind"]["enum"] == ["auto_mapped", "near_match", "new_value"]
