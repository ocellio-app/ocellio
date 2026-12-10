"""Tests for the v1-parity admin ops endpoints (web/admin_ops.py):

  GET  /admin/backup       — full JSON export (cron+curl workflow)
  POST /admin/auth-reset   — recovery escape hatch: wipe auth state, keep graph
  POST /admin/db-reset     — dev reset: wipe user state, keep registry

Auth is v1's static admin Bearer token (OCELLIO_ADMIN_TOKEN_HASH), NOT a web
session — these endpoints are the recovery path when passkeys are gone.
"""
from __future__ import annotations

import json
import uuid

import pytest
from uuid_extensions import uuid7

from ocellio.auth.auth_events import record_auth_event
from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.scope import Scope
from ocellio.auth.sessions import COOKIE_NAME
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token, create_user
from ocellio.settings import settings
CF_EDGE = "162.158.0.10"   # inside Cloudflare's 162.158.0.0/15 (client_ip)

AUTH_RESET_PHRASE = "RESET AUTH STATE"
DB_RESET_PHRASE = "RESET ALL USER STATE"


@pytest.fixture
def admin_env(pool, monkeypatch):
    """Configure the static admin token (env-hash) + bootstrap the admin user.

    Returns the plaintext pt_ token — it doubles as the /admin/* Bearer and the
    /bootstrap/session credential (same plaintext, hash stored in both places).
    """
    async def _setup() -> str:
        pt = generate_personal_token()
        monkeypatch.setattr(settings, "admin_token_hash", hash_token(pt))
        await ensure_admin(pool, hash_token(pt))
        return pt
    return _setup


@pytest.fixture
def db_reset_enabled(monkeypatch):
    """a52: db-reset is off by default; the tests of the wipe itself opt in."""
    monkeypatch.setattr(settings, "admin_db_reset_enabled", True)


@pytest.fixture
def auth_reset_enabled(monkeypatch):
    """a57: auth-reset is off by default too; the tests of the wipe itself opt in."""
    monkeypatch.setattr(settings, "admin_auth_reset_enabled", True)


@pytest.fixture
def seed_event(pool):
    async def _seed(event_type="node_created", context="dev"):
        async with pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO events (id, event_type, target, target_id, payload,
                                       context, actor, source)
                   VALUES ($1::uuid, $2, 'node', $3::uuid, '{}'::jsonb, $4,
                           'test', 'test')""",
                str(uuid7()), event_type, str(uuid.uuid4()), context)
    return _seed


@pytest.fixture
def seed_oauth_state(pool):
    """One oauth client + auth code + access token + refresh token for user_id."""
    async def _seed(user_id: str) -> str:
        async with pool.acquire() as conn:
            client_pk = await conn.fetchval(
                """INSERT INTO oauth_clients (client_id, client_name, redirect_uris)
                   VALUES ('client_test1', 'Test Client', '{"https://x.test/cb"}')
                   RETURNING id""")
            await conn.execute(
                """INSERT INTO oauth_auth_codes (code_hash, client_id, user_id,
                                                 redirect_uri, code_challenge, resource)
                   VALUES ($1, $2, $3::uuid, 'https://x.test/cb', 'chal', 'res')""",
                hash_token("code_x"), client_pk, user_id)
            await conn.execute(
                """INSERT INTO oauth_access_tokens (token_hash, client_id, user_id, resource)
                   VALUES ($1, $2, $3::uuid, 'res')""",
                hash_token("ot_x"), client_pk, user_id)
            await conn.execute(
                """INSERT INTO oauth_refresh_tokens (token_hash, client_id, user_id, resource)
                   VALUES ($1, $2, $3::uuid, 'res')""",
                hash_token("or_x"), client_pk, user_id)
        return str(client_pk)
    return _seed


async def _count(pool, table: str) -> int:
    async with pool.acquire() as conn:
        return await conn.fetchval(f"SELECT count(*) FROM {table}")


# ---------------------------------------------------------------------------
# GET /admin/backup — auth
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_backup_missing_bearer_401(admin_env, client_factory):
    await admin_env()
    async with client_factory() as c:
        r = await c.get("/admin/backup")
    assert r.status_code == 401
    assert r.json()["error"] == "unauthorized"


@pytest.mark.asyncio
async def test_backup_wrong_token_401(admin_env, client_factory):
    await admin_env()
    async with client_factory() as c:
        r = await c.get("/admin/backup", headers={"Authorization": "Bearer pt_wrong"})
    assert r.status_code == 401
    assert r.json()["error"] == "invalid_admin_token"


@pytest.mark.asyncio
async def test_backup_db_admin_token_is_not_the_static_token(admin_env, pool, client_factory):
    """A *different* DB personal token (even admin-scoped) is not the configured
    static admin token — v1 parity: only the env token opens /admin/*."""
    await admin_env()
    other = generate_personal_token()
    async with pool.acquire() as conn:
        u = await create_user(conn, name="Other", is_admin=True, email="o@x.test")
        await create_personal_token(conn, user_id=u["id"], token_hash=hash_token(other),
                                    scope=Scope(permission="admin", contexts=None, kinds=None))
    async with client_factory() as c:
        r = await c.get("/admin/backup", headers={"Authorization": f"Bearer {other}"})
    assert r.status_code == 401
    assert r.json()["error"] == "invalid_admin_token"


@pytest.mark.asyncio
async def test_backup_401_when_admin_hash_unconfigured(pool, client_factory, monkeypatch):
    monkeypatch.setattr(settings, "admin_token_hash", "")
    async with client_factory() as c:
        r = await c.get("/admin/backup", headers={"Authorization": "Bearer pt_anything"})
    assert r.status_code == 401
    assert r.json()["error"] == "invalid_admin_token"


# ---------------------------------------------------------------------------
# GET /admin/backup — shape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_backup_shape_without_audit(admin_env, pool, client_factory,
                                           seed_node, seed_edge, seed_event):
    pt = await admin_env()
    n1 = await seed_node(title="Alpha")
    n2 = await seed_node(title="Beta", kind="secret")
    await seed_edge(n1, n2)
    await seed_event()
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO schema_registry (scope, name, observed_count)
               VALUES ('kind', 'concept', 3), ('relation', 'relates_to', 2)""")
        await record_auth_event(conn, event_type="login_success", ip="10.0.0.1",
                                user_agent="UA")

    async with client_factory() as c:
        r = await c.get("/admin/backup", headers={"Authorization": f"Bearer {pt}"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    body = r.json()

    # v1 top-level keys, activity_log absent without include_audit=1
    assert set(body) == {"version", "exported_at", "entities", "edges",
                         "entity_kinds", "relations", "users"}
    assert body["version"]
    date = body["exported_at"][:10]
    assert r.headers["content-disposition"] == \
        f'attachment; filename="ocellio-backup-{date}.json"'

    assert {e["title"] for e in body["entities"]} == {"Alpha", "Beta"}
    # secret-kind nodes are included — v1's backup is admin-only and complete
    assert any(e["kind"] == "secret" for e in body["entities"])
    assert all("search_tsv" not in e for e in body["entities"])
    assert len(body["edges"]) == 1
    assert body["edges"][0]["src_id"] == n1
    assert [k["name"] for k in body["entity_kinds"]] == ["concept"]
    assert [k["name"] for k in body["relations"]] == ["relates_to"]
    # users carry no hash/secret columns
    assert len(body["users"]) == 1
    assert not any("hash" in k or "secret" in k for u in body["users"] for k in u)


@pytest.mark.asyncio
async def test_backup_include_audit(admin_env, pool, client_factory, seed_event):
    pt = await admin_env()
    await seed_event(event_type="node_created")
    await seed_event(event_type="node_updated")
    async with pool.acquire() as conn:
        await record_auth_event(conn, event_type="login_failure", outcome="failure",
                                ip="10.0.0.9", user_agent="UA")

    async with client_factory() as c:
        r = await c.get("/admin/backup?include_audit=1",
                        headers={"Authorization": f"Bearer {pt}"})
    assert r.status_code == 200
    body = r.json()
    assert "activity_log" in body and "auth_events" in body
    # newest first (DESC by seq)
    assert [e["event_type"] for e in body["activity_log"]] == \
        ["node_updated", "node_created"]
    # a51: the backup logs itself before exporting, so it is the newest row
    assert body["auth_events"][0]["event_type"] == "admin_op"
    assert body["auth_events"][0]["detail"] == {"endpoint": "backup", "include_audit": True}
    assert body["auth_events"][1]["event_type"] == "login_failure"
    assert body["auth_events"][1]["ip"] == "10.0.0.9"
    date = body["exported_at"][:10]
    assert r.headers["content-disposition"] == \
        f'attachment; filename="ocellio-backup-with-audit-{date}.json"'

    # include_audit=0 (explicit) keeps audit out
    async with client_factory() as c:
        r0 = await c.get("/admin/backup?include_audit=0",
                         headers={"Authorization": f"Bearer {pt}"})
    assert "activity_log" not in r0.json()


@pytest.mark.asyncio
async def test_backup_db_failure_500(admin_env, pool, client_factory):
    pt = await admin_env()
    async with pool.acquire() as conn:
        await conn.execute("DROP TABLE schema_registry")
    async with client_factory() as c:
        r = await c.get("/admin/backup", headers={"Authorization": f"Bearer {pt}"})
    assert r.status_code == 500
    assert r.json()["error"] == "backup_failed"
    assert r.json()["message"]


# ---------------------------------------------------------------------------
# POST /admin/auth-reset
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auth_reset_requires_bearer(admin_env, client_factory):
    await admin_env()
    async with client_factory() as c:
        r = await c.post("/admin/auth-reset", json={"confirm": AUTH_RESET_PHRASE})
    assert r.status_code == 401
    assert r.json()["error"] == "unauthorized"


@pytest.mark.asyncio
async def test_auth_reset_is_off_by_default_even_for_the_admin_token(
        admin_env, pool, client_factory, seed_node):
    """a57: without OCELLIO_ADMIN_AUTH_RESET_ENABLED the valid admin token gets 403,
    no user, token or share is wiped and the attempt is on record. One leaked
    admin token must not be able to lock everybody out."""
    assert settings.admin_auth_reset_enabled is False
    pt = await admin_env()
    await seed_node()
    async with client_factory() as c:
        r = await c.post("/admin/auth-reset", json={"confirm": AUTH_RESET_PHRASE},
                         headers={"Authorization": f"Bearer {pt}"})
    assert r.status_code == 403
    assert r.json()["error"] == "auth_reset_disabled"
    assert await _count(pool, "users") == 1
    assert await _count(pool, "personal_tokens") == 1
    assert await _count(pool, "nodes") == 1
    rows = await _admin_ops(pool)
    assert [(r["outcome"], r["actor"], r["detail"]) for r in rows] == [
        ("failure", "admin_token", {"endpoint": "auth-reset", "result": "disabled"})]


@pytest.mark.asyncio
async def test_auth_reset_off_still_refuses_a_wrong_token_with_401(admin_env, client_factory):
    await admin_env()
    async with client_factory() as c:
        r = await c.post("/admin/auth-reset", json={"confirm": AUTH_RESET_PHRASE},
                         headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_auth_reset_invalid_json_400(admin_env, auth_reset_enabled, client_factory):
    pt = await admin_env()
    async with client_factory() as c:
        r = await c.post("/admin/auth-reset", content=b"not json",
                         headers={"Authorization": f"Bearer {pt}",
                                  "Content-Type": "application/json"})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_json"


@pytest.mark.asyncio
async def test_auth_reset_wrong_phrase_400_and_nothing_wiped(admin_env, auth_reset_enabled, pool,
                                                             client_factory):
    pt = await admin_env()
    async with client_factory() as c:
        for bad in ({"confirm": "reset auth state"}, {"confirm": "RESET"}, {}):
            r = await c.post("/admin/auth-reset", json=bad,
                             headers={"Authorization": f"Bearer {pt}"})
            assert r.status_code == 400
            assert r.json()["error"] == "confirm_required"
            assert AUTH_RESET_PHRASE in r.json()["message"]
    assert await _count(pool, "users") == 1
    assert await _count(pool, "personal_tokens") == 1


@pytest.mark.asyncio
async def test_auth_reset_wipes_auth_state_preserves_graph(
        admin_env, auth_reset_enabled, pool, client_factory, seed_node, seed_edge, seed_event,
        seed_user, mint_session, enroll_passkey, seed_oauth_state):
    pt = await admin_env()
    # auth state: second user + token, session, passkey, challenge, oauth, share
    uid = await seed_user(is_admin=False)
    await mint_session(uid)
    await enroll_passkey(uid)
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO webauthn_challenges (user_id, purpose, challenge)
               VALUES ($1::uuid, 'login', 'chal')""", uid)
        await conn.execute(
            """INSERT INTO share_tokens (token_hash, user_id) VALUES ($1, $2::uuid)""",
            hash_token("sh_x"), uid)
        await record_auth_event(conn, event_type="login_success", user_id=uid)
    await seed_oauth_state(uid)
    # graph content
    n1 = await seed_node()
    n2 = await seed_node(title="Other")
    await seed_edge(n1, n2)
    await seed_event()

    async with client_factory() as c:
        r = await c.post("/admin/auth-reset", json={"confirm": AUTH_RESET_PHRASE},
                         headers={"Authorization": f"Bearer {pt}"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    deleted = body["deleted"]
    assert deleted["users"] == 2
    assert deleted["user_sessions"] == 1
    assert deleted["passkeys"] == 1
    assert deleted["webauthn_challenges"] == 1
    assert deleted["personal_tokens"] == 1  # bootstrap admin's pt_ row (seed_user has none)
    assert deleted["oauth_auth_codes"] == 1
    assert deleted["oauth_access_tokens"] == 1
    assert deleted["oauth_refresh_tokens"] == 1
    assert deleted["share_tokens"] == 1
    assert "preserved" in body["note"]

    # auth state gone (admin re-seeded from OCELLIO_ADMIN_TOKEN_HASH: 1 user/token)
    assert await _count(pool, "user_sessions") == 0
    assert await _count(pool, "passkeys") == 0
    assert await _count(pool, "webauthn_challenges") == 0
    assert await _count(pool, "oauth_auth_codes") == 0
    assert await _count(pool, "oauth_access_tokens") == 0
    assert await _count(pool, "oauth_refresh_tokens") == 0
    assert await _count(pool, "share_tokens") == 0
    assert await _count(pool, "users") == 1
    assert await _count(pool, "personal_tokens") == 1
    # graph + audit + oauth client registrations intact
    assert await _count(pool, "nodes") == 2
    assert await _count(pool, "edges") == 1
    assert await _count(pool, "events") == 1
    # the seeded row survives; a51 adds the admin_op row of this reset
    assert await _count(pool, "auth_events") == 2
    async with pool.acquire() as conn:
        detail = await conn.fetchval(
            "SELECT detail FROM auth_events WHERE event_type = 'admin_op'")
    assert json.loads(detail) == {"endpoint": "auth-reset", "result": "wiped"}
    assert await _count(pool, "oauth_clients") == 1


@pytest.mark.asyncio
async def test_auth_reset_token_count_excludes_oauth(admin_env, auth_reset_enabled, pool,
                                                     client_factory):
    """personal_tokens count covers exactly the pt_ rows (bootstrap admin only here)."""
    pt = await admin_env()
    async with client_factory() as c:
        r = await c.post("/admin/auth-reset", json={"confirm": AUTH_RESET_PHRASE},
                         headers={"Authorization": f"Bearer {pt}"})
    assert r.status_code == 200
    assert r.json()["deleted"]["personal_tokens"] == 1


@pytest.mark.asyncio
async def test_auth_reset_reopens_bootstrap(admin_env, auth_reset_enabled, pool, client_factory,
                                            enroll_passkey):
    """CRITICAL acceptance: authenticator lost → auth-reset → bootstrap works again."""
    pt = await admin_env()
    # admin enrolled a passkey → bootstrap is closed
    async with pool.acquire() as conn:
        admin_id = await conn.fetchval("SELECT id FROM users WHERE is_admin")
    await enroll_passkey(str(admin_id))
    async with client_factory() as c:
        closed_page = await c.get("/bootstrap")
        closed_mint = await c.post("/bootstrap/session",
                                   headers={"Authorization": f"Bearer {pt}"})
    assert closed_page.status_code == 302
    assert closed_mint.status_code == 403

    async with client_factory() as c:
        r = await c.post("/admin/auth-reset", json={"confirm": AUTH_RESET_PHRASE},
                         headers={"Authorization": f"Bearer {pt}"})
    assert r.status_code == 200
    assert r.json()["admin_reseeded"] is True

    # bootstrap page renders again, and the SAME admin token mints a session
    async with client_factory() as c:
        page = await c.get("/bootstrap")
        mint = await c.post("/bootstrap/session",
                            headers={"Authorization": f"Bearer {pt}"})
    assert page.status_code == 200
    assert mint.status_code == 200
    assert COOKIE_NAME in mint.headers.get("set-cookie", "")


# ---------------------------------------------------------------------------
# POST /admin/db-reset
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_db_reset_wrong_phrase_400_and_nothing_wiped(admin_env, db_reset_enabled, pool,
                                                           client_factory, seed_node):
    pt = await admin_env()
    await seed_node()
    async with client_factory() as c:
        for bad in ("RESET ALL", AUTH_RESET_PHRASE, "reset all user state"):
            r = await c.post("/admin/db-reset", json={"confirm": bad},
                             headers={"Authorization": f"Bearer {pt}"})
            assert r.status_code == 400
            assert r.json()["error"] == "confirm_required"
            assert DB_RESET_PHRASE in r.json()["message"]
    assert await _count(pool, "nodes") == 1
    assert await _count(pool, "users") == 1


@pytest.mark.asyncio
async def test_db_reset_wipes_user_state_preserves_registry(
        admin_env, db_reset_enabled, pool, client_factory, seed_node, seed_edge, seed_event,
        seed_user, mint_session, enroll_passkey, seed_oauth_state):
    pt = await admin_env()
    uid = await seed_user()
    await mint_session(uid)
    await enroll_passkey(uid)
    await seed_oauth_state(uid)
    n1 = await seed_node()
    n2 = await seed_node(title="Other")
    await seed_edge(n1, n2)
    await seed_event()
    async with pool.acquire() as conn:
        await record_auth_event(conn, event_type="login_success", user_id=uid)
        await conn.execute(
            """INSERT INTO embeddings (node_id, model, vector, content_hash)
               VALUES ($1::uuid, 'stub', $2::vector, 'h')""",
            n1, "[" + ",".join(["0"] * 1024) + "]")
        await conn.execute(
            "INSERT INTO curator_queue (node_id, context) VALUES ($1::uuid, 'dev')", n1)
        a, b = sorted([n1, n2])
        await conn.execute(
            """INSERT INTO co_retrieval (a_id, b_id, context, count)
               VALUES ($1::uuid, $2::uuid, 'dev', 3)""", a, b)
        await conn.execute(
            """INSERT INTO proposals (id, action_type, payload, confidence, proposed_by, context)
               VALUES ($1::uuid, 'link', '{}'::jsonb, 0.5, 'curator', 'dev')""",
            str(uuid7()))
        await conn.execute(
            """INSERT INTO share_tokens (token_hash, user_id) VALUES ($1, $2::uuid)""",
            hash_token("sh_y"), uid)
        # registry family — must survive
        await conn.execute(
            """INSERT INTO schema_registry (scope, name, observed_count)
               VALUES ('kind', 'concept', 3), ('relation', 'relates_to', 2)""")
        await conn.execute(
            """INSERT INTO canonical_keys (scope, key, canonical)
               VALUES ('kind', 'concept', 'concept')""")
        await conn.execute(
            """INSERT INTO label_aliases (surface_form, canonical, scope)
               VALUES ('rel-to', 'relates_to', 'label')""")
        await conn.execute("INSERT INTO contexts (name) VALUES ('dev')")

    async with client_factory() as c:
        r = await c.post("/admin/db-reset", json={"confirm": DB_RESET_PHRASE},
                         headers={"Authorization": f"Bearer {pt}"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    deleted = body["deleted"]
    assert deleted["nodes"] == 2
    assert deleted["edges"] == 1
    assert deleted["events"] == 1
    assert deleted["auth_events"] == 1
    assert deleted["embeddings"] == 1
    assert deleted["curator_queue"] == 1
    assert deleted["co_retrieval"] == 1
    assert deleted["proposals"] == 1
    assert deleted["share_tokens"] == 1
    assert deleted["users"] == 2
    assert "intact" in body["note"]

    for table in ("nodes", "edges", "events", "embeddings",
                  "curator_queue", "co_retrieval", "proposals", "share_tokens",
                  "user_sessions", "passkeys", "webauthn_challenges",
                  "oauth_auth_codes", "oauth_access_tokens", "oauth_refresh_tokens"):
        assert await _count(pool, table) == 0, table
    # a51: the reset is the first row of the new auth log, written after the wipe
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT event_type, detail FROM auth_events")
    assert [(r["event_type"], json.loads(r["detail"])) for r in rows] == \
        [("admin_op", {"endpoint": "db-reset", "result": "wiped"})]
    # admin re-seeded
    assert await _count(pool, "users") == 1
    assert await _count(pool, "personal_tokens") == 1
    # registry family + client registrations survive (v1: entity_kinds/relations)
    assert await _count(pool, "schema_registry") == 2
    assert await _count(pool, "canonical_keys") == 1
    assert await _count(pool, "label_aliases") == 1
    assert await _count(pool, "contexts") == 1
    assert await _count(pool, "oauth_clients") == 1

    # bootstrap reopened with the same token
    async with client_factory() as c:
        mint = await c.post("/bootstrap/session",
                            headers={"Authorization": f"Bearer {pt}"})
    assert mint.status_code == 200


@pytest.mark.asyncio
async def test_db_reset_partial_failure_returns_200_with_minus_one(
        admin_env, db_reset_enabled, pool, client_factory, seed_node):
    """v1 graceful degradation: a failing table is reported as -1, the rest proceeds."""
    pt = await admin_env()
    await seed_node()
    async with pool.acquire() as conn:
        await conn.execute("DROP TABLE co_retrieval")
    async with client_factory() as c:
        r = await c.post("/admin/db-reset", json={"confirm": DB_RESET_PHRASE},
                         headers={"Authorization": f"Bearer {pt}"})
    assert r.status_code == 200
    assert r.json()["deleted"]["co_retrieval"] == -1
    assert r.json()["deleted"]["nodes"] == 1
    assert await _count(pool, "nodes") == 0


@pytest.mark.asyncio
async def test_db_reset_is_off_by_default_even_for_the_admin_token(
        admin_env, pool, client_factory, seed_node):
    """a52: without OCELLIO_ADMIN_DB_RESET_ENABLED the valid admin token gets 403,
    nothing is wiped and the attempt is on record."""
    assert settings.admin_db_reset_enabled is False
    pt = await admin_env()
    await seed_node()
    async with client_factory() as c:
        r = await c.post("/admin/db-reset", json={"confirm": DB_RESET_PHRASE},
                         headers={"Authorization": f"Bearer {pt}"})
    assert r.status_code == 403
    assert r.json()["error"] == "db_reset_disabled"
    assert await _count(pool, "nodes") == 1
    assert await _count(pool, "users") == 1
    rows = await _admin_ops(pool)
    assert [(r["outcome"], r["actor"], r["detail"]) for r in rows] == [
        ("failure", "admin_token", {"endpoint": "db-reset", "result": "disabled"})]


@pytest.mark.asyncio
async def test_db_reset_off_still_refuses_a_wrong_token_with_401(admin_env, client_factory):
    await admin_env()
    async with client_factory() as c:
        r = await c.post("/admin/db-reset", json={"confirm": DB_RESET_PHRASE},
                         headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_db_reset_requires_bearer(admin_env, client_factory):
    await admin_env()
    async with client_factory() as c:
        r = await c.post("/admin/db-reset", json={"confirm": DB_RESET_PHRASE})
    assert r.status_code == 401


# --------------------------------------------------------------------------- #
# a51: every /admin/* call is audited (incident 06ace4e0)
# --------------------------------------------------------------------------- #


async def _admin_ops(pool) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT outcome, actor, ip, user_agent, detail FROM auth_events "
            "WHERE event_type = 'admin_op' ORDER BY seq")
    return [{**dict(r), "ip": str(r["ip"]) if r["ip"] else None,
             "detail": json.loads(r["detail"])} for r in rows]


@pytest.mark.asyncio
async def test_admin_refusals_are_audited(admin_env, pool, client_factory):
    await admin_env()
    async with client_factory(peer=CF_EDGE) as c:   # the header counts only from Cloudflare
        await c.get("/admin/backup", headers={"CF-Connecting-IP": "198.51.100.4",
                                              "User-Agent": "probe/1"})
        await c.get("/admin/backup", headers={"Authorization": "Bearer pt_" + "W" * 32})
        await c.post("/admin/db-reset", headers={"Authorization": "Bearer nope"},
                     json={"confirm": "RESET ALL USER STATE"})
    rows = await _admin_ops(pool)
    assert [(r["outcome"], r["detail"]) for r in rows] == [
        ("failure", {"endpoint": "backup", "reason": "unauthorized"}),
        ("failure", {"endpoint": "backup", "reason": "invalid_admin_token"}),
        ("failure", {"endpoint": "db-reset", "reason": "invalid_admin_token"}),
    ]
    assert rows[0]["ip"] == "198.51.100.4" and rows[0]["user_agent"] == "probe/1"
    assert {r["actor"] for r in rows} == {"public"}


@pytest.mark.asyncio
async def test_admin_reset_without_confirm_is_audited_and_wipes_nothing(
        admin_env, db_reset_enabled, auth_reset_enabled, pool, client_factory):
    pt = await admin_env()
    async with client_factory() as c:
        r = await c.post("/admin/auth-reset", headers={"Authorization": f"Bearer {pt}"},
                         json={"confirm": "please"})
        assert r.status_code == 400
        r = await c.post("/admin/db-reset", headers={"Authorization": f"Bearer {pt}"},
                         content=b"not json")
        assert r.status_code == 400
    rows = await _admin_ops(pool)
    assert [(r["outcome"], r["actor"], r["detail"]) for r in rows] == [
        ("success", "admin_token", {"endpoint": "auth-reset", "result": "confirm_required"}),
        ("success", "admin_token", {"endpoint": "db-reset", "result": "invalid_json"}),
    ]
    assert await _count(pool, "users") == 1


@pytest.mark.asyncio
async def test_admin_refusal_flood_is_throttled_without_audit_rows(admin_env, pool,
                                                                   client_factory):
    """Review a51: refusals write audit rows, so a flood must stop at the limit
    instead of becoming an unthrottled write path."""
    pt = await admin_env()
    async with client_factory(peer=CF_EDGE) as c:
        codes = [(await c.get("/admin/backup",
                              headers={"CF-Connecting-IP": "198.51.100.9"})).status_code
                 for _ in range(14)]
        ok = await c.get("/admin/backup", headers={"Authorization": f"Bearer {pt}",
                                                   "CF-Connecting-IP": "198.51.100.9"})
    assert codes == [401] * 10 + [429] * 4
    assert ok.status_code == 200          # a valid admin token is never throttled
    rows = await _admin_ops(pool)
    assert sum(r["outcome"] == "failure" for r in rows) == 10
    async with pool.acquire() as conn:
        hits = await conn.fetchval(
            "SELECT count(*) FROM auth_events WHERE event_type = 'rate_limit_hit'")
    assert hits == 1                      # one report per window and IP


@pytest.mark.asyncio
async def test_crashed_reset_is_audited_as_failure(admin_env, auth_reset_enabled, pool,
                                                   client_factory, monkeypatch):
    from ocellio.web import admin_ops

    async def boom(conn, tables):
        raise RuntimeError("disk full")

    monkeypatch.setattr(admin_ops, "_wipe_tables", boom)
    pt = await admin_env()
    async with client_factory() as c:
        with pytest.raises(RuntimeError):
            await c.post("/admin/auth-reset", headers={"Authorization": f"Bearer {pt}"},
                         json={"confirm": "RESET AUTH STATE"})
    rows = await _admin_ops(pool)
    assert [(r["outcome"], r["actor"], r["detail"]) for r in rows] == [
        ("failure", "admin_token", {"endpoint": "auth-reset", "result": "error"})]


def test_production_compose_never_passes_the_reset_flags():
    """a57: the wipes stay off in production because the Coolify compose does
    not forward their flags; a value set in the Coolify UI never reaches the app."""
    from pathlib import Path
    repo = Path(__file__).resolve().parents[2]
    compose = (repo / "deploy" / "coolify" / "docker-compose.yml").read_text()
    for flag in ("OCELLIO_ADMIN_DB_RESET_ENABLED", "OCELLIO_ADMIN_AUTH_RESET_ENABLED"):
        assert flag not in compose, flag
