"""MCP connect_repo (GitHub App, agent-first — Spec §6.4) end-to-end over JSON-RPC.

Harness mirrors tests/mcp/test_write_tools.py (real bearer auth, real Postgres,
lifespan-driven ASGI app). connect_repo never talks to GitHub — no network mock
needed. Status derivation comes from github_app.project_connection_status
(fresh DB, no github_app row → 'app_missing' as soon as a repo is set).
"""
from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager

import anyio
import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport
from mcp.server.transport_security import TransportSecuritySettings

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token
from ocellio.core.nodes import create_node
from ocellio.domain.events import CreateNode
from ocellio.embed.client import StubEmbedder
from ocellio.integrations import github_app
from ocellio.mcp.server import create_mcp_server
from ocellio.settings import settings

_HEADERS = {"Content-Type": "application/json",
            "Accept": "application/json, text/event-stream"}


# ---------------------------------------------------------------------------
# ASGI lifespan + JSON-RPC helpers (identical shape to test_write_tools.py)
# ---------------------------------------------------------------------------


@asynccontextmanager
async def run_lifespan(app):
    startup_done = anyio.Event()
    shutdown = anyio.Event()
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "lifespan.startup"}
        await shutdown.wait()
        return {"type": "lifespan.shutdown"}

    async def send(event):
        if event["type"] == "lifespan.startup.complete":
            startup_done.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(app, {"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)
        await startup_done.wait()
        try:
            yield
        finally:
            shutdown.set()


def _parse(resp: httpx.Response) -> dict:
    text = resp.text.strip()
    if "text/event-stream" in resp.headers.get("content-type", "") or text.startswith("data:"):
        for line in text.splitlines():
            if line.strip().startswith("data:"):
                return json.loads(line.strip()[5:].strip())
    return json.loads(text)


def _payload(result: dict) -> dict:
    """Tool result as dict; a non-JSON text block (e.g. 'Unknown tool: …') is
    surfaced as {'_raw': text} so a missing registration fails loudly."""
    for block in result.get("result", {}).get("content", []):
        if block.get("type") == "text":
            try:
                return json.loads(block["text"])
            except (json.JSONDecodeError, KeyError):
                return {"_raw": block["text"]}
    return {"_raw": json.dumps(result)}


async def _call(client, token, tool, args, *, req_id=10) -> dict:
    headers = dict(_HEADERS)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    init = await client.post("/", headers=headers, json={
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                   "clientInfo": {"name": "t", "version": "0"}}})
    assert init.status_code in (200, 202), init.text
    sid = init.headers.get("mcp-session-id")
    if sid:
        headers["mcp-session-id"] = sid
    await client.post("/", headers=headers,
                      json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    resp = await client.post("/", headers=headers, json={
        "jsonrpc": "2.0", "id": req_id, "method": "tools/call",
        "params": {"name": tool, "arguments": args}})
    assert resp.status_code == 200, resp.text
    return _parse(resp)


def _mcp_app(pool):
    server = create_mcp_server(
        pool, StubEmbedder(),
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    return server.streamable_http_app()


async def _connect(pool, token, args: dict) -> dict:
    app = _mcp_app(pool)
    async with run_lifespan(app):
        async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                     base_url="http://testserver") as c:
            return _payload(await _call(c, token, "connect_repo", args))


# ---------------------------------------------------------------------------
# Fixtures / seeding
# ---------------------------------------------------------------------------


@pytest.fixture
async def admin_token(pool):
    plaintext = generate_personal_token()
    await ensure_admin(pool, hash_token(plaintext))
    return plaintext


async def _token(pool, scope: Scope) -> str:
    async with pool.acquire() as conn:
        uid = (await conn.fetchrow("SELECT id FROM users ORDER BY created_at LIMIT 1"))["id"]
        plaintext = generate_personal_token()
        await create_personal_token(conn, user_id=uid, token_hash=hash_token(plaintext),
                                    scope=scope, label="t")
    return plaintext


@pytest.fixture
async def dev_write_token(pool, admin_token):
    return await _token(pool, Scope(permission="write", contexts=["dev"], kinds=None))


@pytest.fixture
async def read_token(pool, admin_token):
    return await _token(pool, Scope(permission="read", contexts=None, kinds=None))


async def _project(pool, *, context="dev", kind="project", title="ocellio") -> str:
    node = await create_node(
        pool, CreateNode(title=title, kind=kind, context=context, properties={}), actor="t")
    return str(node["id"])


async def _github_repo(pool, pid: str) -> str | None:
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT properties->>'github_repo' FROM nodes WHERE id=$1::uuid", pid)


async def _version(pool, pid: str) -> int:
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT version FROM nodes WHERE id=$1::uuid", pid)


async def _updates(pool, pid: str) -> int:
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT count(*) FROM events "
            "WHERE target_id=$1::uuid AND event_type='node_updated'", pid)


# ---------------------------------------------------------------------------
# Enforcement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_only_token_denied(pool, read_token):
    pid = await _project(pool)
    out = await _connect(pool, read_token, {"project_id": pid, "repo": "acme-org/ocellio"})
    assert "error" in out, out
    assert out["error"]["domain_code"] == "permission_denied"
    assert await _github_repo(pool, pid) is None


@pytest.mark.asyncio
async def test_context_outside_scope_answers_like_missing_project(pool, dev_write_token):
    """Task 06abbce9: a project in a foreign context answers like an unknown
    id — no permission_denied naming its context."""
    pid = await _project(pool, context="privat")
    out = await _connect(pool, dev_write_token, {"project_id": pid, "repo": "acme-org/ocellio"})
    missing = await _connect(pool, dev_write_token,
                             {"project_id": "00000000-0000-7000-8000-000000000000",
                              "repo": "acme-org/ocellio"})
    assert "error" in out, out
    assert out["error"]["domain_code"] == "not_found"
    assert "privat" not in out["error"]["message"]
    assert (out["error"]["message"].replace(pid, "<id>")
            == missing["error"]["message"].replace("00000000-0000-7000-8000-000000000000", "<id>"))
    assert await _github_repo(pool, pid) is None


@pytest.mark.asyncio
async def test_kind_outside_scope_answers_like_missing_project(pool, admin_token):
    """Task 16950805: a token whose kind scope lacks 'project' gets the same
    not_found as for an unknown id. A permission_denied after the lookup told
    a kinds=['note'] token which ids are active projects."""
    pid = await _project(pool)
    token = await _token(pool, Scope(permission="write", contexts=None, kinds=["note"]))
    hidden = await _connect(pool, token, {"project_id": pid, "repo": "acme-org/ocellio"})
    missing_id = str(uuid.uuid4())
    missing = await _connect(pool, token, {"project_id": missing_id, "repo": "a/b"})
    assert "error" in hidden and "error" in missing, (hidden, missing)
    assert hidden["error"]["domain_code"] == "not_found"
    assert (hidden["error"]["message"].replace(pid, "<id>")
            == missing["error"]["message"].replace(missing_id, "<id>"))
    assert await _github_repo(pool, pid) is None
    assert await _version(pool, pid) == 1


@pytest.mark.asyncio
async def test_kind_outside_scope_hides_foreign_context_project(pool, admin_token):
    """The kind check depends on the scope alone, so it must run before the
    lookup. Run after the context check, a context- AND kind-scoped token got
    permission_denied naming the foreign context for an active project there,
    but not_found for an unknown id — an oracle for foreign project ids."""
    pid = await _project(pool, context="privat")
    token = await _token(pool, Scope(permission="write", contexts=["dev"], kinds=["note"]))
    hidden = await _connect(pool, token, {"project_id": pid, "repo": "acme-org/ocellio"})
    missing_id = str(uuid.uuid4())
    missing = await _connect(pool, token, {"project_id": missing_id, "repo": "a/b"})
    assert "error" in hidden and "error" in missing, (hidden, missing)
    assert hidden["error"]["domain_code"] == "not_found", hidden
    assert "privat" not in hidden["error"]["message"]
    assert (hidden["error"]["message"].replace(pid, "<id>")
            == missing["error"]["message"].replace(missing_id, "<id>"))
    assert await _github_repo(pool, pid) is None


@pytest.mark.asyncio
async def test_non_project_node_not_found(pool, admin_token):
    nid = await _project(pool, kind="task", title="Nur ein Task")
    out = await _connect(pool, admin_token, {"project_id": nid, "repo": "acme-org/ocellio"})
    assert "error" in out, out
    assert out["error"]["domain_code"] == "not_found"
    assert await _github_repo(pool, nid) is None


@pytest.mark.asyncio
async def test_unknown_or_malformed_id_not_found(pool, admin_token):
    out = await _connect(pool, admin_token, {"project_id": str(uuid.uuid4()), "repo": "a/b"})
    assert "error" in out, out
    assert out["error"]["domain_code"] == "not_found"
    out = await _connect(pool, admin_token, {"project_id": "nope", "repo": "a/b"})
    assert "error" in out, out
    assert out["error"]["domain_code"] == "not_found"


@pytest.mark.asyncio
async def test_invalid_repo_rejected(pool, admin_token):
    pid = await _project(pool)
    out = await _connect(pool, admin_token, {"project_id": pid, "repo": "just-a-name"})
    assert "error" in out, out
    assert out["error"]["domain_code"] == "invalid_argument"
    assert await _github_repo(pool, pid) is None
    assert await _version(pool, pid) == 1


# ---------------------------------------------------------------------------
# Success paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_success_sets_github_repo_and_reports_app_missing(pool, dev_write_token):
    pid = await _project(pool, context="dev")
    out = await _connect(pool, dev_write_token,
                         {"project_id": pid, "repo": "https://github.com/acme-org/ocellio.git"})
    assert "error" not in out, out
    assert out["project_id"] == pid
    assert out["repo"] == "acme-org/ocellio"
    assert out["status"] == "app_missing"
    assert out["status_label"] == github_app.STATUS_LABEL["app_missing"]
    assert out["install_url"] is None
    assert out["short_id"] == pid.replace("-", "")[-8:]
    assert len(out["short_id"]) == 8
    assert f"Refs: {out['short_id']}" in out["convention"]
    assert "last 8 hex" in out["convention"]
    assert "GitHub App" in out["next_step"]
    assert await _github_repo(pool, pid) == "acme-org/ocellio"
    assert await _version(pool, pid) == 2
    assert await _updates(pool, pid) == 1


@pytest.mark.asyncio
async def test_status_query_without_repo(pool, admin_token):
    pid = await _project(pool)
    out = await _connect(pool, admin_token, {"project_id": pid})
    assert "error" not in out, out
    assert out["repo"] is None
    assert out["status"] == "no_repo"
    assert out["status_label"] == github_app.STATUS_LABEL["no_repo"]
    assert "connect_repo" in out["next_step"]
    assert await _version(pool, pid) == 1

    await _connect(pool, admin_token, {"project_id": pid, "repo": "umbrella-org/plexus"})
    out = await _connect(pool, admin_token, {"project_id": pid})
    assert out["repo"] == "umbrella-org/plexus"
    assert out["status"] == "app_missing"
    assert await _version(pool, pid) == 2


@pytest.mark.asyncio
async def test_idempotent_same_repo_no_new_version(pool, admin_token):
    pid = await _project(pool)
    first = await _connect(pool, admin_token, {"project_id": pid, "repo": "acme-org/ocellio"})
    assert first["repo"] == "acme-org/ocellio"
    second = await _connect(pool, admin_token,
                            {"project_id": pid, "repo": "  https://github.com/acme-org/ocellio/ "})
    assert "error" not in second, second
    assert second["repo"] == "acme-org/ocellio"
    assert await _version(pool, pid) == 2
    assert await _updates(pool, pid) == 1


@pytest.mark.asyncio
async def test_not_installed_reports_install_url(pool, admin_token, monkeypatch):
    monkeypatch.setattr(settings, "webhook_enc_key", Fernet.generate_key().decode())
    async with pool.acquire() as conn:
        await github_app.store_app(
            conn, app_id=4711, slug="ocellio-test", name="ocellio (test)",
            html_url="https://github.com/apps/ocellio-test", owner_login="owner",
            webhook_secret="s3cret", created_by=None)
    pid = await _project(pool)
    out = await _connect(pool, admin_token, {"project_id": pid, "repo": "acme-org/ocellio"})
    assert "error" not in out, out
    assert out["status"] == "not_installed"
    assert out["status_label"] == github_app.STATUS_LABEL["not_installed"]
    assert out["install_url"] == "https://github.com/apps/ocellio-test/installations/new"
    assert "acme-org" in out["next_step"]
    assert out["install_url"] in out["next_step"]
