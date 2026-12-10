"""koseki S1-07: switching the issuer on at startup. Discovery never blocks the
start; a bad configuration logs one clear error and keeps the mode off."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid

import pytest

from ocellio.auth import issuer
from ocellio.auth.issuer import IssuerDenied
from ocellio.auth.issuer_setup import start_issuer, stop_issuer
from ocellio.auth.resolve import resolve_bearer, resolve_scope_from_token
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token, create_user
from ocellio.auth.scope import Scope
from ocellio.settings import Settings


def _settings(email: str, **kw) -> Settings:
    base = {"identity_issuer_url": "https://127.0.0.1:9", "identity_client_id": "ocellio",
            "identity_client_secret": "ksk_x", "identity_owner_email": email,
            "identity_ceiling_permission": "write", "identity_ceiling_contexts": "dev",
            "identity_ceiling_kinds": "*", "identity_timeout_s": 0.5}
    return Settings(**{**base, **kw})


async def _person(conn) -> tuple[str, str]:
    email = f"p{uuid.uuid4().hex}@x.test"
    u = await create_user(conn, name="P", is_admin=False, email=email)
    return u["id"], email


@pytest.mark.asyncio
async def test_off_without_settings(pool):
    assert await start_issuer(pool, Settings()) is None and issuer.get_runtime() is None


@pytest.mark.parametrize("bad", [{"identity_ceiling_contexts": ""},
                                 {"identity_ceiling_permission": "admin"},
                                 {"identity_owner_email": "nobody@x.test"}])
@pytest.mark.asyncio
async def test_a_bad_configuration_logs_an_error_and_stays_off(pool, caplog, bad):
    async with pool.acquire() as conn:
        _uid, email = await _person(conn)
    with caplog.at_level(logging.ERROR, logger="ocellio.auth.issuer"):
        assert await start_issuer(pool, _settings(email, **bad)) is None
    assert issuer.get_runtime() is None
    assert any("identity issuer stays off" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_an_unreachable_issuer_never_blocks_the_start(pool):
    async with pool.acquire() as conn:
        uid, email = await _person(conn)
        plain = generate_personal_token()
        await create_personal_token(conn, user_id=uid, token_hash=hash_token(plain),
                                    scope=Scope(permission="write"), label="t")
    began = time.monotonic()
    started = await start_issuer(pool, _settings(email))
    try:
        assert time.monotonic() - began < 0.5            # returned before any discovery
        assert started is not None and issuer.get_runtime() is started[0]
        await asyncio.sleep(0.1)
        async with pool.acquire() as conn:
            own = await resolve_scope_from_token(conn, plain)      # own tokens keep working
        with pytest.raises(IssuerDenied) as exc:
            await resolve_bearer(pool, "kst_whatever")
        assert own.user_id == uid
        assert exc.value.status == 503 and exc.value.domain_code == "issuer_unavailable"
    finally:
        await stop_issuer(started)
    assert issuer.get_runtime() is None
