"""koseki S1-07 against the real koseki mock (koseki repo: npm run mock).

Runs only with OCELLIO_TEST_ISSUER_MOCK_URL set (e.g. http://localhost:4010);
skipped otherwise. The mock's service keys and credentials are public test
data from koseki's docs/integration-guide.md and only work against the mock.
"""
from __future__ import annotations

import os
import uuid

import httpx
import pytest

from ocellio.auth import issuer
from ocellio.auth.issuer import ACTIVE_TTL, IssuerDenied, IssuerRuntime
from ocellio.auth.issuer_config import IssuerConfig
from ocellio.auth.resolve import resolve_bearer
from ocellio.auth.scope import Scope
from ocellio.auth.users import create_user

from ._issuer_fake import Clock

MOCK = os.environ.get("OCELLIO_TEST_ISSUER_MOCK_URL", "").rstrip("/")
pytestmark = pytest.mark.skipif(not MOCK, reason="OCELLIO_TEST_ISSUER_MOCK_URL not set")

KEY_A = "ksk_mock-service-a-key-000000000000000000000000"
MISTY_A = "kst_mock-misty-laptop-a000000000000000000000000"
MISTY_B = "kst_mock-misty-laptop-b000000000000000000000000"
MISTY_OLD = "kst_mock-misty-old-a000000000000000000000000000"
STORM_A = "kst_mock-storm-server-a000000000000000000000000"


def _runtime(key: str = KEY_A, clock: Clock | None = None,
             owner_id: str = "00000000-0000-0000-0000-000000000000") -> IssuerRuntime:
    cfg = IssuerConfig(issuer=MOCK, client_id="service-a", client_secret=key,
                       owner_email="o@x.test", ceiling=Scope(permission="write",
                                                             contexts=["dev"]),
                       timeout_s=3.0)
    return IssuerRuntime(cfg, owner_id=owner_id, clock=clock or Clock())


async def _mock(method: str, path: str) -> None:
    async with httpx.AsyncClient() as c:
        (await c.request(method, f"{MOCK}{path}")).raise_for_status()


@pytest.mark.asyncio
async def test_discovery_and_an_active_credential_of_this_service():
    rt = _runtime()
    assert await rt.discover() and rt.introspection_endpoint == f"{MOCK}/oauth/introspect"
    ident = (await rt.check(MISTY_A)).identity
    assert ident.name == "misty" and ident.subject.startswith("agt_")
    assert ident.setup_id and ident.setup_id.startswith("stp_")
    await rt.aclose()


@pytest.mark.parametrize("token", [MISTY_B, MISTY_OLD, STORM_A])
@pytest.mark.asyncio
async def test_other_service_blocked_setup_or_blocked_agent_are_inactive(token):
    rt = _runtime()
    await rt.discover()
    with pytest.raises(IssuerDenied) as exc:
        await rt.check(token)
    assert exc.value.status == 401 and MOCK in exc.value.message
    await rt.aclose()


@pytest.mark.asyncio
async def test_a_wrong_service_key_is_a_configuration_error():
    rt = _runtime(key="ksk_mock-wrong")
    await rt.discover()
    with pytest.raises(IssuerDenied) as exc:
        await rt.check(MISTY_A)
    assert exc.value.status == 503 and exc.value.code == "issuer_misconfigured"
    await rt.aclose()


@pytest.mark.asyncio
async def test_a_suspension_reaches_ocellio_within_a_minute():
    clock = Clock()
    rt = _runtime(clock=clock)
    await rt.discover()
    await rt.check(MISTY_A)
    await _mock("POST", "/mock/agents/misty/suspend")
    try:
        assert (await rt.check(MISTY_A)).via == "cache"      # still inside 60 s
        clock.advance(ACTIVE_TTL + 1)
        with pytest.raises(IssuerDenied) as exc:
            await rt.check(MISTY_A)
        assert exc.value.status == 401
    finally:
        await _mock("POST", "/mock/agents/misty/activate")
        await rt.aclose()


@pytest.mark.asyncio
async def test_first_contact_end_to_end(pool):
    async with pool.acquire() as conn:
        owner = await create_user(conn, name="Robin", is_admin=False,
                                  email=f"o{uuid.uuid4().hex}@x.test")
    rt = _runtime(owner_id=owner["id"])
    await rt.discover()
    issuer.set_runtime(rt)
    try:
        auth = await resolve_bearer(pool, MISTY_A)
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT name, issuer, subject, owner_id::text AS owner "
                                      "FROM users WHERE id=$1::uuid", auth.user_id)
    finally:
        issuer.set_runtime(None)
        await rt.aclose()
    assert (row["name"], row["issuer"], row["owner"]) == ("misty", MOCK, owner["id"])
    assert row["subject"].startswith("agt_") and auth.principal_type == "agent"
