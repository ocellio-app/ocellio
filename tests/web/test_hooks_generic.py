import pytest
from cryptography.fernet import Fernet

from ocellio.auth.scope import Scope
from ocellio.auth import webhook_sources as ws
from ocellio.canon.registry import register_value
from ocellio.settings import settings


@pytest.fixture(autouse=True)
def _enc_key(monkeypatch):
    monkeypatch.setattr(settings, "webhook_enc_key", Fernet.generate_key().decode())


async def _mk_generic(pool, *, slug="ci", kinds=None, contexts=None, target="dev"):
    async with pool.acquire() as conn:
        src, token = await ws.create_source(
            conn, name=slug, slug=slug, type="generic",
            scope=Scope(permission="write", contexts=contexts, kinds=kinds),
            target_context=target, created_by=None)
    return src, token


@pytest.mark.asyncio
async def test_generic_requires_token(client_factory):
    async with client_factory() as c:
        r = await c.post("/hooks/generic", json={"kind": "note", "title": "x"})
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_generic_unknown_token_401(client_factory):
    async with client_factory() as c:
        r = await c.post("/hooks/generic", headers={"Authorization": "Bearer whk_nope"},
                         json={"kind": "note", "title": "x"})
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_generic_creates_document_with_source_context(pool, client_factory):
    _, token = await _mk_generic(pool, kinds=["document"], contexts=["dev"], target="dev")
    async with client_factory() as c:
        r = await c.post("/hooks/generic",
                         headers={"Authorization": f"Bearer {token}"},
                         json={"kind": "document", "title": "Runbook Y",
                               "properties": {"document_type": "runbook"}})
    assert r.status_code == 200
    assert r.json()["id"]


@pytest.mark.asyncio
async def test_generic_scope_lane_blocks_other_kind(pool, client_factory):
    _, token = await _mk_generic(pool, kinds=["fact"], contexts=["dev"])
    async with client_factory() as c:
        r = await c.post("/hooks/generic",
                         headers={"Authorization": f"Bearer {token}"},
                         json={"kind": "document", "title": "x"})
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_generic_kind_denial_names_the_raw_kind(pool, client_factory):
    """F040 review: the 403 names the payload kind as sent, not what it
    resolves to — otherwise a source could probe which kinds exist and how
    they are spelled canonically ('Decision' -> "decision")."""
    async with pool.acquire() as conn:
        await register_value(conn, "kind", "decision")
    _, token = await _mk_generic(pool, kinds=["note"], contexts=["dev"])
    details = {}
    async with client_factory() as c:
        for raw in ("Decision", "Nope Kind"):
            r = await c.post("/hooks/generic",
                             headers={"Authorization": f"Bearer {token}"},
                             json={"kind": raw, "title": "x"})
            assert r.status_code == 403, r.text
            details[raw] = r.json()["detail"]
    assert '"decision"' not in details["Decision"]
    assert (details["Decision"].replace('"Decision"', '"<raw>"')
            == details["Nope Kind"].replace('"Nope Kind"', '"<raw>"'))


@pytest.mark.asyncio
async def test_generic_offenum_document_type_422(pool, client_factory):
    _, token = await _mk_generic(pool, kinds=["document"], contexts=["dev"])
    async with client_factory() as c:
        r = await c.post("/hooks/generic",
                         headers={"Authorization": f"Bearer {token}"},
                         json={"kind": "document", "title": "Bad",
                               "properties": {"document_type": "marketing"}})
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_generic_revoked_source_401(pool, client_factory):
    src, token = await _mk_generic(pool, kinds=["document"], contexts=["dev"])
    async with pool.acquire() as conn:
        await ws.revoke_source(conn, src.id)
    async with client_factory() as c:
        r = await c.post("/hooks/generic",
                         headers={"Authorization": f"Bearer {token}"},
                         json={"kind": "document", "title": "x"})
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_generic_secret_kind_forbidden(pool, client_factory):
    _, token = await _mk_generic(pool, kinds=None)
    async with client_factory() as c:
        r = await c.post("/hooks/generic",
                         headers={"Authorization": f"Bearer {token}"},
                         json={"kind": "secret", "title": "x"})
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_generic_alias_kind_canonicalized_for_gate(pool, client_factory):
    _, token = await _mk_generic(pool, kinds=None)
    async with client_factory() as c:
        r = await c.post("/hooks/generic",
                         headers={"Authorization": f"Bearer {token}"},
                         json={"kind": "Commit", "title": "x"})
    assert r.status_code == 422
    assert r.json().get("detail") == "contract_violation"


@pytest.mark.asyncio
async def test_generic_idempotency_key_scoped_per_source(pool, client_factory):
    # Two DISTINCT sources supplying the SAME client idempotency_key must NOT
    # collide: each must get its own node. Otherwise the second source silently
    # dedups against the first and receives the first source's node id (write-drop
    # + foreign node-id disclosure across source boundaries).
    _, token_a = await _mk_generic(pool, slug="ci-a", kinds=["note"], contexts=["dev"])
    _, token_b = await _mk_generic(pool, slug="ci-b", kinds=["note"], contexts=["dev"])
    payload = {"kind": "note", "title": "Same key", "idempotency_key": "shared-123"}
    async with client_factory() as c:
        r_a = await c.post("/hooks/generic",
                           headers={"Authorization": f"Bearer {token_a}"}, json=payload)
        r_b = await c.post("/hooks/generic",
                           headers={"Authorization": f"Bearer {token_b}"}, json=payload)
    assert r_a.status_code == 200
    assert r_b.status_code == 200
    assert r_b.json()["idempotent_hit"] is False
    assert r_a.json()["id"] != r_b.json()["id"]


@pytest.mark.asyncio
async def test_generic_oversized_content_length_413(pool, client_factory, monkeypatch):
    """An advertised Content-Length over webhook_max_body_bytes is rejected 413
    BEFORE the body is buffered into memory (memory-exhaustion DoS guard). The
    body itself stays under the cap, so only the pre-body guard can answer here —
    the post-read len(raw) check would let this request through."""
    monkeypatch.setattr(settings, "webhook_max_body_bytes", 100)
    _, token = await _mk_generic(pool, kinds=["note"], contexts=["dev"])
    body = b'{"kind": "note", "title": "x"}'   # 30 bytes, well under the 100-byte cap
    async with client_factory() as c:
        r = await c.post("/hooks/generic", content=body,
                         headers={"Authorization": f"Bearer {token}",
                                  "Content-Length": "5000"})
    assert r.status_code == 413
    assert r.json()["detail"] == "payload too large"


@pytest.mark.asyncio
async def test_generic_link_target_out_of_scope_context_422(pool, client_factory,
                                                            seed_node):
    """A links[] entry pointing at a node OUTSIDE the source's scope contexts is
    not a usable link target: 422, and nothing is written."""
    target = await seed_node(kind="decision", title="ADR target", context="privat")
    _, token = await _mk_generic(pool, kinds=["note"], contexts=["dev"], target="dev")
    async with client_factory() as c:
        r = await c.post("/hooks/generic",
                         headers={"Authorization": f"Bearer {token}"},
                         json={"kind": "note", "title": "Linked note",
                               "links": [{"to_id": target, "relation": "relates_to"}]})
    assert r.status_code == 422
    assert r.json()["detail"] == f"link target {target} not found"
    async with pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM nodes WHERE title = 'Linked note'") == 0


@pytest.mark.asyncio
async def test_generic_link_target_out_of_scope_kind_422(pool, client_factory, seed_node):
    """Task 16950805, parity with the save_entity link targets: a node whose
    kind lies outside the source's kind scope is no usable link target either.
    Same 422 as a missing target, and nothing is written."""
    target = await seed_node(kind="decision", title="ADR in dev", context="dev")
    _, token = await _mk_generic(pool, kinds=["note"], contexts=["dev"], target="dev")
    async with client_factory() as c:
        r = await c.post("/hooks/generic",
                         headers={"Authorization": f"Bearer {token}"},
                         json={"kind": "note", "title": "Kind-linked note",
                               "links": [{"to_id": target, "relation": "relates_to"}]})
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == f"link target {target} not found"
    async with pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM nodes WHERE title = 'Kind-linked note'") == 0


async def _node_and_event_count(pool) -> tuple[int, int]:
    async with pool.acquire() as conn:
        return (await conn.fetchval("SELECT count(*) FROM nodes"),
                await conn.fetchval("SELECT count(*) FROM events"))


@pytest.mark.asyncio
@pytest.mark.parametrize("payload, detail", [
    ({"kind": "skill", "title": "Skill: x"}, "skill kind not allowed for webhooks"),
    ({"kind": "Skill", "title": "Skill: x"}, "skill kind not allowed for webhooks"),
    ({"kind": "note", "title": "x", "properties": {"agent_user_id": "u"}},
     "agent binding not allowed for webhooks"),
    ({"kind": "note", "title": "x", "properties": {"agent_user_id": None}},
     "agent binding not allowed for webhooks"),
])
async def test_generic_skill_and_agent_binding_forbidden(pool, client_factory,
                                                         payload, detail):
    """ADR-AZ 06aca125 §5.2: skills and agent bindings are written only by an
    admin user. A webhook acts for no user — 403 for every source, and neither
    a node nor an event comes into being."""
    _, token = await _mk_generic(pool, kinds=None)
    before = await _node_and_event_count(pool)
    async with client_factory() as c:
        r = await c.post("/hooks/generic",
                         headers={"Authorization": f"Bearer {token}"}, json=payload)
    assert r.status_code == 403, r.text
    assert r.json() == {"detail": detail}
    assert await _node_and_event_count(pool) == before
