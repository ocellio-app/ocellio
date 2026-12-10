"""koseki S1-07: the local principal of an issuer agent (ADR-AO 06aef45b,
spec 06b0a85c §4 points 6 to 10) through resolve_scope_from_token."""
from __future__ import annotations

import json
import uuid

import pytest

from ocellio.auth import issuer
from ocellio.auth.agents import AgentRefused, list_agents, narrow_agent_ceiling
from ocellio.auth.effective import EffectiveDenied
from ocellio.auth.issuer import IssuerDenied
from ocellio.auth.resolve import resolve_bearer
from ocellio.auth.users import create_user
from ocellio.core.nodes import create_node
from ocellio.domain.events import CreateNode
from ocellio.web.actors import user_names

from ._issuer_fake import ISSUER, SETUP, SUB, FakeIssuer, runtime

TOKEN = "kst_test-misty-a"


async def _human(conn, name="Owner", admin=False) -> str:
    u = await create_user(conn, name=name, is_admin=admin, email=f"h{uuid.uuid4().hex}@x.test")
    return u["id"]


@pytest.fixture
async def setup(pool):
    """An owner, a fake issuer with one active credential, the runtime switched on."""
    async with pool.acquire() as conn:
        owner = await _human(conn, "Robin")
    fake = FakeIssuer()
    fake.active(TOKEN)
    rt = runtime(fake, owner_id=owner, contexts=["dev"], kinds=None)
    issuer.set_runtime(rt)
    yield owner, fake, rt
    issuer.set_runtime(None)
    await rt.aclose()


async def _resolve(pool, token=TOKEN, log_cached=True):
    return await resolve_bearer(pool, token, log_cached=log_cached)


@pytest.mark.asyncio
async def test_without_an_issuer_a_foreign_token_resolves_to_nothing(pool):
    assert issuer.get_runtime() is None
    assert await _resolve(pool, "kst_whatever") is None


@pytest.mark.asyncio
async def test_first_contact_creates_an_agent_principal_owned_by_the_configured_person(
        pool, setup):
    owner, _fake, _rt = setup
    auth = await _resolve(pool)
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT name, principal_type, owner_id::text AS owner_id, is_admin, issuer, "
            "subject, ceiling_permission, ceiling_contexts, ceiling_kinds "
            "FROM users WHERE id = $1::uuid", auth.user_id)
    assert dict(row) == {"name": "misty", "principal_type": "agent", "owner_id": owner,
                         "is_admin": False, "issuer": ISSUER, "subject": SUB,
                         "ceiling_permission": "write", "ceiling_contexts": ["dev"],
                         "ceiling_kinds": None}
    # the answer said owner "somebody-else": never a source of rights or ownership
    assert auth.actor_id == auth.user_id and auth.token_kind == "issuer"
    assert auth.principal_type == "agent" and auth.setup_id == SETUP
    assert auth.scope.permission == "write" and auth.scope.contexts == ["dev"]


@pytest.mark.asyncio
async def test_the_pair_finds_the_principal_again_never_the_name(pool, setup):
    _owner, fake, _rt = setup
    first = await _resolve(pool)
    fake.active("kst_test-other", sub="agt_01JDQ7M4X2ZZZZZZZZZZZZZZZZ", name="misty2")
    other = await _resolve(pool, "kst_test-other")
    fake.active("kst_test-misty-b", name="misty")          # second setup, same agent
    again = await _resolve(pool, "kst_test-misty-b")
    assert again.user_id == first.user_id != other.user_id


@pytest.mark.asyncio
async def test_a_rename_at_the_issuer_is_taken_unchanged(pool, setup):
    _owner, fake, rt = setup
    auth = await _resolve(pool)
    fake.active("kst_test-misty-b", name="Misty-Renamed")
    await _resolve(pool, "kst_test-misty-b")
    async with pool.acquire() as conn:
        name = await conn.fetchval("SELECT name FROM users WHERE id=$1::uuid", auth.user_id)
        ev = await conn.fetchrow("SELECT detail FROM auth_events WHERE user_id=$1::uuid "
                                 "AND event_type='user_renamed'", auth.user_id)
    assert name == "Misty-Renamed"
    assert json.loads(ev["detail"]) == {"old": "misty", "new": "Misty-Renamed", "via": "issuer"}


@pytest.mark.asyncio
async def test_a_name_held_by_an_own_account_is_refused_without_a_suffix(pool, setup):
    async with pool.acquire() as conn:
        await _human(conn, "MISTY")                      # case does not matter
    with pytest.raises(IssuerDenied) as exc:
        await _resolve(pool)
    assert exc.value.status == 403 and exc.value.code == "name_conflict"
    assert "'misty'" in exc.value.message and ISSUER in exc.value.message
    async with pool.acquire() as conn:
        n = await conn.fetchval("SELECT count(*) FROM users WHERE issuer IS NOT NULL")
    assert n == 0                                        # no account, no "misty-2"


@pytest.mark.asyncio
async def test_a_deactivated_own_account_does_not_block_the_name(pool, setup):
    async with pool.acquire() as conn:
        holder = await _human(conn, "misty")
        await conn.execute("UPDATE users SET is_active=false WHERE id=$1::uuid", holder)
    assert (await _resolve(pool)).principal_type == "agent"


@pytest.mark.asyncio
async def test_the_agent_is_never_admin_and_opens_no_web_session(pool, setup):
    auth = await _resolve(pool)
    assert auth.scope.permission != "admin" and not auth.scope.is_admin()
    assert auth.opens_web_session() is False


@pytest.mark.asyncio
async def test_an_admin_owner_still_gives_at_most_write(pool):
    async with pool.acquire() as conn:
        admin = await _human(conn, "Root", admin=True)
    fake = FakeIssuer()
    fake.active(TOKEN)
    rt = runtime(fake, owner_id=admin, contexts=None, kinds=None)   # ceiling "*", "*"
    issuer.set_runtime(rt)
    try:
        auth = await _resolve(pool)
    finally:
        issuer.set_runtime(None)
        await rt.aclose()
    assert auth.scope.permission == "write" and auth.scope.contexts is None


@pytest.mark.asyncio
async def test_a_deactivated_owner_switches_the_agent_off(pool, setup):
    owner, _fake, _rt = setup
    await _resolve(pool)
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET is_active=false WHERE id=$1::uuid", owner)
    with pytest.raises(EffectiveDenied) as exc:
        await _resolve(pool)
    assert exc.value.status == 401


@pytest.mark.asyncio
async def test_the_owner_narrows_the_agent_and_the_next_request_obeys(pool, setup):
    owner, _fake, _rt = setup
    auth = await _resolve(pool)
    async with pool.acquire() as conn:
        assert await narrow_agent_ceiling(conn, owner_id=owner, agent_id=auth.user_id,
                                          permission="read", contexts=None, kinds=["note"])
        with pytest.raises(AgentRefused) as wider:
            await narrow_agent_ceiling(conn, owner_id=owner, agent_id=auth.user_id,
                                       permission="write", contexts=None, kinds=None)
        agents = await list_agents(conn, owner)
    narrowed = await _resolve(pool)
    assert wider.value.code == "wider"
    assert (narrowed.scope.permission, narrowed.scope.contexts, narrowed.scope.kinds) == (
        "read", ["dev"], ["note"])
    assert [(a["name"], a["subject"]) for a in agents] == [("misty", SUB)]


@pytest.mark.asyncio
async def test_writes_carry_the_principal_and_the_ui_shows_name_and_agent_id(pool, setup):
    auth = await _resolve(pool)
    node = await create_node(pool, CreateNode(kind="note", title="from koseki", context="dev"),
                             actor=auth.actor_id)
    async with pool.acquire() as conn:
        created_by = await conn.fetchval("SELECT created_by FROM nodes WHERE id=$1",
                                         uuid.UUID(str(node["id"])))
        actor = await conn.fetchval("SELECT actor FROM events WHERE target_id=$1 "
                                    "ORDER BY seq LIMIT 1", uuid.UUID(str(node["id"])))
        names = await user_names(conn)
    assert created_by == actor == auth.user_id
    assert names[auth.user_id] == f"misty (Robin) · agt_…{SUB[-6:]}"


@pytest.mark.asyncio
async def test_every_decision_is_logged_with_the_setup_id_never_the_token(pool, setup):
    _owner, fake, _rt = setup
    await _resolve(pool)
    fake.inactive("kst_test-revoked")
    with pytest.raises(IssuerDenied):
        await _resolve(pool, "kst_test-revoked")
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT event_type, outcome, detail::text AS detail "
                                "FROM auth_events WHERE event_type IN "
                                "('issuer_credential', 'agent_created') ORDER BY seq")
        dump = " ".join(r["detail"] for r in await conn.fetch(
            "SELECT detail::text AS detail FROM auth_events"))
    kinds = [(r["event_type"], r["outcome"]) for r in rows]
    assert kinds == [("agent_created", "success"), ("issuer_credential", "success"),
                     ("issuer_credential", "failure")]
    accepted = json.loads(rows[1]["detail"])
    assert accepted["setup_id"] == SETUP and accepted["via"] == "issuer"
    assert json.loads(rows[2]["detail"])["reason"] == "credential_inactive"
    assert "kst_" not in dump


def _request(token: str):
    from starlette.requests import Request
    return Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]})


@pytest.mark.parametrize("mode,status", [("inactive", 401), ("down", 503)])
@pytest.mark.asyncio
async def test_the_rest_api_answers_401_or_503_with_the_message(pool, setup, mode, status):
    from fastapi import HTTPException

    from ocellio.auth.resolve import resolve_scope
    _owner, fake, _rt = setup
    if mode == "inactive":
        fake.inactive(TOKEN)
    else:
        fake.mode = "down"
    with pytest.raises(HTTPException) as exc:
        await resolve_scope(_request(TOKEN), pool)
    assert exc.value.status_code == status
    assert (ISSUER in exc.value.detail) and exc.value.detail.split(":")[0] in (
        "credential_inactive", "issuer_unavailable")


@pytest.mark.parametrize("token", ["pt_unknown", "ot_unknown", "or_refresh", "st_session",
                                   "sh_share", "plain-garbage"])
@pytest.mark.asyncio
async def test_tokens_without_the_issuer_prefix_never_reach_the_issuer(pool, setup, token):
    _owner, fake, _rt = setup
    assert await _resolve(pool, token) is None               # 401 as today
    assert fake.introspections == []


@pytest.mark.asyncio
async def test_a_rename_onto_an_own_account_name_is_refused_and_logged(pool, setup):
    _owner, fake, _rt = setup
    auth = await _resolve(pool)
    async with pool.acquire() as conn:
        await _human(conn, "Storm")
    fake.active("kst_test-misty-b", name="storm")
    with pytest.raises(IssuerDenied) as exc:
        await _resolve(pool, "kst_test-misty-b")
    async with pool.acquire() as conn:
        name = await conn.fetchval("SELECT name FROM users WHERE id=$1::uuid", auth.user_id)
        ev = await conn.fetchval("SELECT detail::text FROM auth_events WHERE event_type="
                                 "'issuer_credential' AND outcome='failure' ORDER BY seq DESC "
                                 "LIMIT 1")
    assert exc.value.code == "name_conflict" and exc.value.setup_id == SETUP
    assert name == "misty"                                    # unchanged, no suffix
    assert json.loads(ev)["reason"] == "name_conflict" and json.loads(ev)["setup_id"] == SETUP


@pytest.mark.asyncio
async def test_a_parallel_first_contact_finds_the_winner(pool, setup):
    from ocellio.auth.issuer_principal import _create
    _owner, _fake, rt = setup
    ident = (await rt.check(TOKEN)).identity
    async with pool.acquire() as conn:
        first = await _create(conn, rt, ident)
        second = await _create(conn, rt, ident)               # ON CONFLICT DO NOTHING path
        n = await conn.fetchval("SELECT count(*) FROM users WHERE subject=$1", SUB)
    assert first == second and n == 1


@pytest.mark.asyncio
async def test_cached_acceptances_are_logged_unless_the_caller_logs_every_request(pool, setup):
    await _resolve(pool)                                      # issuer
    await _resolve(pool)                                      # cache, logged
    await _resolve(pool, log_cached=False)                    # cache, caller logs it
    async with pool.acquire() as conn:
        vias = [json.loads(r["detail"]).get("via") for r in await conn.fetch(
            "SELECT detail::text AS detail FROM auth_events WHERE event_type="
            "'issuer_credential' AND outcome='success' ORDER BY seq")]
    assert vias == ["issuer", "cache"]
