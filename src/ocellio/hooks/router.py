"""Inbound webhook ingestion (/hooks/*). DB-backed: the source (and its secret,
scope, target context) is resolved from webhook_sources, not env/settings.
Context is source-bound, never from the payload."""
from __future__ import annotations

import hashlib
import json
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from ocellio.auth.rate_limit import InProcessRateLimiter
from ocellio.auth.scope import (
    ScopeError, check_context, check_kind, has_agent_binding, is_secret_kind,
    is_skill_kind, kind_in_scope, require_write,
)
from ocellio.auth.tokens import hash_token
from ocellio.auth import webhook_sources as ws
from ocellio.canon.resolve import resolve_label
from ocellio.client_ip import rate_key, real_client_ip
from ocellio.core.nodes import create_node_with_edges
from ocellio.domain.errors import NotFound
from ocellio.domain.events import CreateNode
from ocellio.hooks.github_push import handle_push
from ocellio.hooks.signature import verify_github_signature
from ocellio.ingest.adapters.generic import GenericParseError, parse_generic
from ocellio.ingest.validation import validate_node_write
from ocellio.integrations import github_app
from ocellio.settings import settings

router = APIRouter(prefix="/hooks", tags=["hooks"])

_RATE = InProcessRateLimiter(limit=120, window_seconds=60.0)

# App webhook (spec §6.2): IP limiter BEFORE the body, installation limiter AFTER HMAC,
# so foreign installations of the public app do not crowd out the owner's deliveries.
_APP_RATE_IP = InProcessRateLimiter(
    limit=settings.github_app_rate_limit, window_seconds=60.0)
_APP_RATE_INST = InProcessRateLimiter(
    limit=settings.github_app_rate_limit, window_seconds=60.0)
_APP_EVENTS = frozenset({"ping", "installation", "installation_repositories", "push"})


def _client_key(request: Request) -> str:
    # M1: trusted client IP (CF-Connecting-IP first, unforgeable behind
    # Cloudflare) so a spoofed X-Forwarded-For can't mint fresh limiter keys.
    # Task 06aca2a7: an IPv6 client keys on its /64.
    return rate_key(real_client_ip(request))


def _payload_too_large() -> JSONResponse:
    return JSONResponse(status_code=413, content={"detail": "payload too large"})


def _content_length_over_cap(request: Request, cap: int | None = None) -> bool:
    """True if a present, parseable Content-Length exceeds the cap (default:
    settings.webhook_max_body_bytes, read at call time; the App hook passes
    settings.github_app_max_body_bytes).

    Pre-body guard against a memory-exhaustion DoS: a client advertising an
    oversized Content-Length is rejected before we buffer the body into memory.
    A missing/garbage header falls through to the post-read len(raw) check, which
    also catches chunked transfers or a lying Content-Length."""
    limit = settings.webhook_max_body_bytes if cap is None else cap
    raw_len = request.headers.get("Content-Length")
    if raw_len is None:
        return False
    try:
        return int(raw_len) > limit
    except ValueError:
        return False


def _parse_github_payload(raw: bytes, content_type: str) -> dict:
    """GitHub sends application/json (raw JSON) or its DEFAULT
    application/x-www-form-urlencoded (payload=<urlencoded json>). Accept both.
    Raises ValueError on anything unparseable (caller maps to HTTP 400)."""
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct == "application/x-www-form-urlencoded":
        fields = parse_qs(raw.decode("utf-8"))
        payloads = fields.get("payload")
        if not payloads:
            raise ValueError("form body missing 'payload' field")
        return json.loads(payloads[0])
    return json.loads(raw or b"{}")


async def _node_exists_active_in_ctx(pool, to_id: str, scope) -> bool:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT status, context, kind FROM nodes WHERE id = $1::uuid", to_id)
    if row is None or row["status"] != "active":
        return False
    try:
        check_context(scope, row["context"])
    except ScopeError:
        return False
    # Parity with the save_entity link targets (task 16950805): a source may
    # not anchor an edge on a node whose kind lies outside its kind scope.
    if not kind_in_scope(scope, row["kind"]):
        return False
    if is_secret_kind(row["kind"]) and scope.permission != "admin":
        return False
    return True


@router.post("/github")
async def github_app_hook(request: Request) -> Response:
    """App webhook (spec §6.2): IP limiter → body cap → secret → HMAC over the
    raw body (before any parsing) → X-GitHub-Delivery required → event allowlist →
    installation limiter → dispatch. No scope from the DB: the write boundaries
    are fixed in hooks/github_push.py."""
    if _APP_RATE_IP.hit(f"ghapp:ip:{_client_key(request)}"):
        return JSONResponse(status_code=429, content={"detail": "rate_limited"})
    if _content_length_over_cap(request, settings.github_app_max_body_bytes):
        return _payload_too_large()
    pool = request.app.state.pool
    async with pool.acquire() as conn:
        secret = await github_app.get_webhook_secret(conn)
    if secret is None:
        return JSONResponse(status_code=401, content={"detail": "secret unavailable"})
    raw = await request.body()
    if len(raw) > settings.github_app_max_body_bytes:
        return _payload_too_large()
    if not verify_github_signature(secret, raw, request.headers.get("X-Hub-Signature-256")):
        return JSONResponse(status_code=401, content={"detail": "bad_signature"})
    delivery_id = (request.headers.get("X-GitHub-Delivery") or "").strip()
    if not delivery_id:
        return JSONResponse(status_code=400, content={"detail": "missing delivery id"})
    event = (request.headers.get("X-GitHub-Event") or "").strip()
    if event not in _APP_EVENTS:
        return Response(status_code=204)
    if event == "ping":
        async with pool.acquire() as conn:
            await github_app.stamp_ping(conn)
        return Response(status_code=204)

    try:
        payload = _parse_github_payload(raw, request.headers.get("Content-Type", ""))
    except ValueError:
        return JSONResponse(status_code=400, content={"detail": "invalid payload"})
    if not isinstance(payload, dict):
        return JSONResponse(status_code=400, content={"detail": "invalid payload"})
    inst = payload.get("installation")
    inst_id = inst.get("id") if isinstance(inst, dict) else None
    if inst_id is not None and _APP_RATE_INST.hit(f"ghapp:inst:{inst_id}"):
        return JSONResponse(status_code=429, content={"detail": "rate_limited"})

    if event == "installation":
        async with pool.acquire() as conn:
            await github_app.upsert_installation(conn, payload)
        return Response(status_code=204)
    if event == "installation_repositories":
        async with pool.acquire() as conn:
            await github_app.apply_installation_repositories(conn, payload)
        return Response(status_code=204)
    result = await handle_push(pool, delivery_id=delivery_id, payload=payload)
    if result is None:
        return Response(status_code=204)
    return JSONResponse(status_code=200, content=result)


@router.post("/generic")
async def generic_hook(request: Request) -> Response:
    if _RATE.hit(f"gen:{_client_key(request)}"):
        return JSONResponse(status_code=429, content={"detail": "rate_limited"})

    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return JSONResponse(status_code=401, content={"detail": "missing_credentials"})
    token = auth_header[len("Bearer "):].strip()
    pool = request.app.state.pool
    async with pool.acquire() as conn:
        source = await ws.get_source_by_token_hash(conn, hash_token(token))
    if source is None:
        return JSONResponse(status_code=401, content={"detail": "invalid_token"})

    if _content_length_over_cap(request):
        return _payload_too_large()
    raw = await request.body()
    if len(raw) > settings.webhook_max_body_bytes:
        return _payload_too_large()
    try:
        body = json.loads(raw or b"{}")
        # Context is SOURCE-bound, never from the payload.
        body["context"] = source.target_context
        node_fields, edge_specs = parse_generic(body)
    except (ValueError, GenericParseError) as exc:
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    async with pool.acquire() as conn:
        canonical_kind = (
            await resolve_label(conn, "kind", node_fields["kind"], strict=False)
        ).canonical
        canonical_context = (
            await resolve_label(conn, "context", node_fields["context"], strict=True)
        ).canonical

    # ADR 2026-07-02 (token scopes are canonical), analog save_entity: the node
    # is persisted under the RESOLVED target context, so that is what the scope
    # is checked against — an alias created after the source cannot redirect a
    # delivery out of scope, and a surface target that resolves into the scope
    # is not rejected. Denials name the values as configured/sent, never the
    # resolved ones: the resolved kind would let a source probe kind names, and
    # the resolved context would reveal an alias target outside the scope.
    scope = source.scope
    try:
        require_write(scope)
        check_context(scope, canonical_context, shown=source.target_context)
        check_kind(scope, canonical_kind, shown=node_fields["kind"])
    except ScopeError as exc:
        return JSONResponse(status_code=403, content={"detail": str(exc)})

    # kind=secret is hard-blocked for ANY webhook source, regardless of permission.
    if is_secret_kind(canonical_kind):
        return JSONResponse(status_code=403,
                            content={"detail": "secret kind not allowed for webhooks"})
    # Skills and agent bindings are written only by an admin user (ADR-AZ
    # 06aca125); a webhook acts for no user, so it gets neither.
    if is_skill_kind(canonical_kind) or is_skill_kind(node_fields["kind"]):
        return JSONResponse(status_code=403,
                            content={"detail": "skill kind not allowed for webhooks"})
    if has_agent_binding(node_fields["properties"]):
        return JSONResponse(status_code=403,
                            content={"detail": "agent binding not allowed for webhooks"})

    violations = validate_node_write(canonical_kind, node_fields["properties"], edge_specs)
    if violations:
        return JSONResponse(status_code=422, content={
            "detail": "contract_violation",
            "violations": [{"field": v.field, "code": v.code, "message": v.message}
                           for v in violations]})

    for spec in edge_specs:
        if not await _node_exists_active_in_ctx(pool, spec["to_id"], scope):
            return JSONResponse(status_code=422, content={
                "detail": f"link target {spec['to_id']} not found"})

    # Idempotency keys are scoped per source: a client-supplied key from one
    # source must never dedup against (or leak the node id of) another source.
    idem = f"src:{source.id}:" + (body.get("idempotency_key") or ("gen:" + hashlib.sha256(
        json.dumps(body, sort_keys=True).encode()).hexdigest()))
    cmd = CreateNode(
        title=node_fields["title"], kind=node_fields["kind"],
        body=node_fields["body"], properties=node_fields["properties"],
        context=node_fields["context"], idempotency_key=idem)
    try:
        result = await create_node_with_edges(
            pool, cmd, edge_specs, actor=f"webhook:generic:{source.slug}", source="import")
    except NotFound:
        return JSONResponse(status_code=422, content={"detail": "link target not found"})
    try:
        async with pool.acquire() as conn:
            await ws.touch_last_used(conn, source.id)
    except Exception:  # noqa: BLE001 — last_used_at is best-effort, never fail the delivery
        pass
    return JSONResponse(status_code=200, content={
        "id": str(result["id"]), "idempotent_hit": bool(result.get("replayed"))})
