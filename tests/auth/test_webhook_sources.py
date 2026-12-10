import pytest
from cryptography.fernet import Fernet

from ocellio.auth.scope import Scope
from ocellio.auth.tokens import hash_token
from ocellio.auth import webhook_sources as ws
from ocellio.settings import settings


@pytest.fixture(autouse=True)
def _enc_key(monkeypatch):
    monkeypatch.setattr(settings, "webhook_enc_key", Fernet.generate_key().decode())


def _scope():
    return Scope(permission="write", contexts=["dev"], kinds=["document"])


@pytest.mark.asyncio
async def test_create_github_is_blocked(pool):
    """Seit der GitHub-App (Spec 2026-09-09) entstehen github-Quellen nicht mehr
    hier — der Zweig ist fail-closed, ohne DB-Write."""
    async with pool.acquire() as conn:
        with pytest.raises(ValueError, match="GitHub App"):
            await ws.create_source(
                conn, name="repo", slug="repo", type="github",
                scope=_scope(), target_context="dev", created_by=None)
        n = await conn.fetchval("SELECT count(*) FROM webhook_sources")
    assert n == 0


@pytest.mark.asyncio
async def test_create_generic_returns_whk_token_hashed(pool):
    async with pool.acquire() as conn:
        src, token = await ws.create_source(
            conn, name="ci", slug="ci", type="generic",
            scope=_scope(), target_context="dev", created_by=None)
        got = await ws.get_source_by_token_hash(conn, hash_token(token))
    assert token.startswith("whk_")
    assert got is not None and got.id == src.id
    assert got.scope.contexts == ["dev"]


@pytest.mark.asyncio
async def test_cap_enforced(pool, monkeypatch):
    monkeypatch.setattr(settings, "max_webhook_sources", 2)
    async with pool.acquire() as conn:
        await ws.create_source(conn, name="a", slug="a", type="generic",
                               scope=_scope(), target_context="dev", created_by=None)
        await ws.create_source(conn, name="b", slug="b", type="generic",
                               scope=_scope(), target_context="dev", created_by=None)
        with pytest.raises(ws.WebhookLimitError):
            await ws.create_source(conn, name="c", slug="c", type="generic",
                                   scope=_scope(), target_context="dev", created_by=None)


@pytest.mark.asyncio
async def test_cap_boundary_exact(pool, monkeypatch):
    """Creating exactly N sources succeeds; the N+1th raises WebhookLimitError.

    Also exercises the advisory-lock path for the normal (non-error) case.
    """
    cap = 3
    monkeypatch.setattr(settings, "max_webhook_sources", cap)
    async with pool.acquire() as conn:
        created = []
        for i in range(cap):
            src, token = await ws.create_source(
                conn, name=f"src{i}", slug=f"src{i}", type="generic",
                scope=_scope(), target_context="dev", created_by=None)
            assert token.startswith("whk_")
            created.append(src)

        # Exactly cap sources were created.
        assert len(created) == cap

        # The N+1th must be rejected even through the advisory-lock path.
        with pytest.raises(ws.WebhookLimitError):
            await ws.create_source(
                conn, name="overflow", slug="overflow", type="generic",
                scope=_scope(), target_context="dev", created_by=None)


@pytest.mark.asyncio
async def test_create_source_stores_project_id(pool):
    async with pool.acquire() as conn:
        src, _ = await ws.create_source(
            conn, name="ci", slug="ci-pj", type="generic",
            scope=_scope(), target_context="dev",
            created_by=None, project_id="06a2025f-03f1-7f4d-8000-42c05f873b26")
    assert src.project_id == "06a2025f-03f1-7f4d-8000-42c05f873b26"

