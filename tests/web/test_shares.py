import base64
import hashlib
import json as _json
import re
import uuid
from unittest.mock import MagicMock, patch

import pytest

from ocellio.auth.csrf import CSRF_COOKIE
from ocellio.auth.sessions import COOKIE_NAME
from ocellio.auth.tokens import hash_token


def _fake_auth_verification(new_sign_count=1):
    v = MagicMock()
    v.new_sign_count = new_sign_count
    return v


def _client_data(challenge: str) -> str:
    payload = _json.dumps({"type": "webauthn.get", "challenge": challenge,
                           "origin": "http://testserver"}).encode()
    return base64.urlsafe_b64encode(payload).rstrip(b"=").decode()


async def _insert_share(pool, *, node_id, user_id, context="dev",
                        ttl_seconds=3600, revoked=False, consumed=False):
    """Directly insert a share_tokens row; returns the sh_ plaintext."""
    plaintext = "sh_" + uuid.uuid4().hex[:32]
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO share_tokens (token_hash, user_id, node_id, context,
                                         allowed_kinds, expires_at, revoked_at, consumed_at)
               VALUES ($1,$2::uuid,$3::uuid,$4,NULL,
                       now() + ($5 || ' seconds')::interval,
                       CASE WHEN $6 THEN now() END,
                       CASE WHEN $7 THEN now() END)""",
            hash_token(plaintext), user_id, node_id, context,
            str(ttl_seconds), revoked, consumed)
    return plaintext


@pytest.mark.asyncio
async def test_step_up_begin_refuses_secret(client_factory, seed_user, mint_session,
                                            seed_node, enroll_passkey):
    uid = await seed_user()
    tok = await mint_session(uid)
    await enroll_passkey(uid)
    sid = await seed_node(kind="secret", title="S", body="x")
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post("/shares/step-up/begin", json={"entity_id": sid},
                         headers={"X-CSRF-Token": "t"})
    assert r.status_code == 403
    assert r.json()["error"] == "entity_not_shareable"


@pytest.mark.asyncio
async def test_step_up_begin_no_passkey_400(client_factory, seed_user, mint_session, seed_node):
    uid = await seed_user()
    tok = await mint_session(uid)
    nid = await seed_node()
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post("/shares/step-up/begin", json={"entity_id": nid},
                         headers={"X-CSRF-Token": "t"})
    assert r.status_code == 400
    assert r.json()["error"] == "no_passkeys"


@pytest.mark.asyncio
async def test_step_up_begin_requires_csrf(client_factory, seed_user, mint_session,
                                           seed_node, enroll_passkey):
    uid = await seed_user()
    tok = await mint_session(uid)
    await enroll_passkey(uid)
    nid = await seed_node()
    async with client_factory({COOKIE_NAME: tok}) as c:  # no CSRF cookie/header
        r = await c.post("/shares/step-up/begin", json={"entity_id": nid})
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_share_create_consume_once(pool, client_factory, seed_user, mint_session,
                                         seed_node, enroll_passkey):
    uid = await seed_user()
    tok = await mint_session(uid)
    await enroll_passkey(uid)
    nid = await seed_node(kind="concept", title="Shareable", body="public body")

    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        begin = await c.post("/shares/step-up/begin", json={"entity_id": nid},
                             headers={"X-CSRF-Token": "t"})
        assert begin.status_code == 200
        async with pool.acquire() as conn:
            ch = await conn.fetchval(
                "SELECT challenge FROM webauthn_challenges WHERE purpose='stepup:share'")
        # Real browser shape: serializeAssertion (share.js) nests clientDataJSON
        # under response.response — NOT a flat key — so this exercises the
        # production challenge-extraction path.
        finish_body = {"entity_id": nid,
                       "response": {"id": "cred-1",
                                    "response": {"clientDataJSON": _client_data(ch)}}}
        with patch("ocellio.web.shares.webauthn.verify_authentication_response",
                   return_value=_fake_auth_verification()):
            fin = await c.post("/shares/step-up/finish", json=finish_body,
                               headers={"X-CSRF-Token": "t"})
    assert fin.status_code == 200
    url = fin.json()["share"]["url"]
    m = re.search(r"/share/(sh_[A-Za-z0-9]{32})", url)
    assert m
    plaintext = m.group(1)

    async with pool.acquire() as conn:
        stored = await conn.fetchval("SELECT token_hash FROM share_tokens LIMIT 1")
    assert stored == hashlib.sha256(plaintext.encode()).hexdigest()
    assert len(stored) == 64

    async with client_factory() as c:
        first = await c.get(f"/share/{plaintext}")
        second = await c.get(f"/share/{plaintext}")
    assert first.status_code == 200 and "public body" in first.text
    assert second.status_code == 410


@pytest.mark.asyncio
async def test_share_create_audits_events(pool, client_factory, seed_user, mint_session,
                                          seed_node, enroll_passkey):
    """v1 parity: create + consume write an audit trail to the events log."""
    uid = await seed_user()
    tok = await mint_session(uid)
    await enroll_passkey(uid)
    nid = await seed_node(kind="concept", title="Auditable", body="b")
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        await c.post("/shares/step-up/begin", json={"entity_id": nid},
                     headers={"X-CSRF-Token": "t"})
        async with pool.acquire() as conn:
            ch = await conn.fetchval(
                "SELECT challenge FROM webauthn_challenges WHERE purpose='stepup:share'")
        with patch("ocellio.web.shares.webauthn.verify_authentication_response",
                   return_value=_fake_auth_verification()):
            fin = await c.post("/shares/step-up/finish",
                               json={"entity_id": nid,
                                     "response": {"id": "cred-1",
                                                  "response": {"clientDataJSON": _client_data(ch)}}},
                               headers={"X-CSRF-Token": "t"})
    plaintext = re.search(r"/share/(sh_[A-Za-z0-9]{32})", fin.json()["share"]["url"]).group(1)
    async with client_factory() as c:
        await c.get(f"/share/{plaintext}")
    async with pool.acquire() as conn:
        types = [r["event_type"] for r in await conn.fetch(
            "SELECT event_type FROM events WHERE target='share_token' ORDER BY seq")]
    assert "share.created" in types and "share.consumed" in types


@pytest.mark.asyncio
async def test_share_unknown_404(client_factory):
    async with client_factory() as c:
        r = await c.get("/share/sh_" + "A" * 32)
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_share_bad_prefix_404(client_factory):
    async with client_factory() as c:
        r = await c.get("/share/not-a-token")
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_share_revoked_410(pool, client_factory, seed_user, seed_node):
    uid = await seed_user()
    nid = await seed_node(title="X", body="b")
    plaintext = await _insert_share(pool, node_id=nid, user_id=uid, revoked=True)
    async with client_factory() as c:
        r = await c.get(f"/share/{plaintext}")
    assert r.status_code == 410


@pytest.mark.asyncio
async def test_share_secret_drift_403(pool, client_factory, seed_user, seed_node):
    uid = await seed_user()
    nid = await seed_node(kind="concept", title="WasPublic", body="b")
    plaintext = await _insert_share(pool, node_id=nid, user_id=uid)
    # Entity becomes secret after the share was minted.
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET kind='secret' WHERE id=$1::uuid", nid)
    async with client_factory() as c:
        r = await c.get(f"/share/{plaintext}")
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_revoke_owner_and_non_owner(pool, client_factory, seed_user,
                                          mint_session, seed_node):
    owner = await seed_user()
    other = await seed_user()
    nid = await seed_node()
    async with pool.acquire() as conn:
        share_id = await conn.fetchval(
            """INSERT INTO share_tokens (token_hash, user_id, node_id, context, expires_at)
               VALUES ($1,$2::uuid,$3::uuid,'dev', now() + interval '1 hour') RETURNING id""",
            hash_token("sh_" + "z" * 32), owner, nid)
    # Non-owner (non-admin) cannot revoke → 403.
    other_tok = await mint_session(other)
    async with client_factory({COOKIE_NAME: other_tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post(f"/shares/{share_id}/revoke",
                         data={"csrf_token": "t"}, headers={"X-CSRF-Token": "t"})
    assert r.status_code == 403
    # Owner revokes → redirect, row revoked.
    owner_tok = await mint_session(owner)
    async with client_factory({COOKIE_NAME: owner_tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post(f"/shares/{share_id}/revoke",
                         data={"csrf_token": "t"}, headers={"X-CSRF-Token": "t"})
    assert r.status_code == 302
    async with pool.acquire() as conn:
        revoked = await conn.fetchval(
            "SELECT revoked_at FROM share_tokens WHERE id=$1::uuid", str(share_id))
    assert revoked is not None


@pytest.mark.asyncio
async def test_share_rate_limited_429(client_factory):
    async with client_factory() as c:
        statuses = [(await c.get("/share/sh_" + "B" * 32)).status_code for _ in range(11)]
    assert statuses[-1] == 429
    assert statuses[0] == 404  # before the cap, unknown token resolves normally


# --------------------------------------------------------------------------- #
# v1-parity: three output formats on the public consume route
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_consume_raw_renders_rich_markdown(pool, client_factory, seed_user, seed_node):
    uid = await seed_user()
    nid = await seed_node(kind="concept", title="Vector idx", body="## H\n\nprose",
                          context="dev")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET properties='{\"priority\": \"high\"}'::jsonb "
                           "WHERE id=$1::uuid", nid)
    tok = await _insert_share(pool, node_id=nid, user_id=uid)
    async with client_factory() as c:
        r = await c.get(f"/share/{tok}?raw")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/markdown")
    assert r.text.startswith("# Vector idx")
    assert "**kind:** concept" in r.text and "**status:** active" in r.text
    assert '"priority": "high"' in r.text
    assert "*Shared via ocellio" in r.text


@pytest.mark.asyncio
async def test_consume_raw_json_full_payload(pool, client_factory, seed_user, seed_node):
    uid = await seed_user()
    nid = await seed_node(kind="concept", title="JSON node", body="b", context="dev")
    tok = await _insert_share(pool, node_id=nid, user_id=uid)
    async with client_factory() as c:
        r = await c.get(f"/share/{tok}?raw=json")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    data = _json.loads(r.text)
    assert data["title"] == "JSON node" and data["version"] == 1
    assert "created_at" in data and "updated_at" in data and "attributes" in data
    assert "created_by" not in data


@pytest.mark.asyncio
async def test_consume_format_md_alias_still_works(pool, client_factory, seed_user, seed_node):
    uid = await seed_user()
    nid = await seed_node(title="Alias", body="b")
    tok = await _insert_share(pool, node_id=nid, user_id=uid)
    async with client_factory() as c:
        r = await c.get(f"/share/{tok}?format=md")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/markdown")


@pytest.mark.asyncio
async def test_consume_default_is_html(pool, client_factory, seed_user, seed_node):
    uid = await seed_user()
    nid = await seed_node(title="HTML node", body="body text here")
    tok = await _insert_share(pool, node_id=nid, user_id=uid)
    async with client_factory() as c:
        r = await c.get(f"/share/{tok}")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert "body text here" in r.text


@pytest.mark.asyncio
async def test_consume_audit_captures_ip_and_format(pool, client_factory, seed_user, seed_node):
    """v1 parity: the consume audit records ip + format (forensic trail)."""
    uid = await seed_user()
    nid = await seed_node(title="Audited", body="b")
    tok = await _insert_share(pool, node_id=nid, user_id=uid)
    async with client_factory() as c:
        await c.get(f"/share/{tok}?raw=json")
    async with pool.acquire() as conn:
        payload = await conn.fetchval(
            "SELECT payload FROM events WHERE event_type='share.consumed' "
            "AND target='share_token' ORDER BY seq DESC LIMIT 1")
    data = payload if isinstance(payload, dict) else _json.loads(payload)
    assert data["format"] == "json"
    assert "ip" in data and "user_agent" in data


@pytest.mark.asyncio
async def test_shares_list_partitions_into_v1_sections(pool, client_factory, seed_user,
                                                       mint_session, seed_node):
    """v1 parity: Active / Consumed (with IP+UA) / Expired-revoked sections."""
    uid = await seed_user()
    tok = await mint_session(uid)
    na = await seed_node(title="ActiveNode")
    nc = await seed_node(title="ConsumedNode")
    nr = await seed_node(title="RevokedNode")
    await _insert_share(pool, node_id=na, user_id=uid)                 # active
    pc = await _insert_share(pool, node_id=nc, user_id=uid)            # → consumed below
    pr = await _insert_share(pool, node_id=nr, user_id=uid, revoked=True)  # inactive
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE share_tokens SET consumed_at=now(), consumed_ip='203.0.113.7', "
            "consumed_ua='curl/8.1' WHERE token_hash=$1", hash_token(pc))
        aid = await conn.fetchval("SELECT id FROM share_tokens WHERE node_id=$1::uuid", na)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/shares")
    body = r.text
    assert r.status_code == 200
    assert "ActiveNode" in body and "ConsumedNode" in body and "RevokedNode" in body
    assert "203.0.113.7" in body and "curl/8.1" in body   # Consumed shows IP + UA
    assert "revoked" in body                               # inactive reason
    assert f"/shares/{aid}/revoke" in body                 # active offers revoke


@pytest.mark.asyncio
async def test_shares_list_formats_dates(pool, client_factory, seed_user, mint_session,
                                         seed_node):
    """Dates render like in every other table (the dt filter; owner 2026-12-08:
    one design across the settings pages), never as a raw timestamp."""
    uid = await seed_user()
    tok = await mint_session(uid)
    nid = await seed_node(title="Listed")
    await _insert_share(pool, node_id=nid, user_id=uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/shares")
    assert r.status_code == 200
    from ocellio.web.templates import _dt_filter
    created = await pool.fetchval("SELECT created_at FROM share_tokens WHERE node_id = $1::uuid", nid)
    assert f"<td>{_dt_filter(created)}</td>" in r.text               # same format as dt
    assert ".000" not in r.text and "+00:00" not in r.text          # no raw timestamp
