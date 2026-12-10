"""
ocellio.mcp.tools.nodes — save_entity, update_entity, archive_entity, get_entity (S2-D).

Scope enforcement:
- save_entity:    require_write; is_secret → require_admin; check_context +
                  check_kind on the RESOLVED canonical values (ADR 2026-07-02).
- update_entity:  require_write + fetch node → check_context; kind outside
                  the kind scope → not_found (task 16950805); secret node →
                  require_admin.
- archive_entity: as update_entity.
- get_entity:     require_read + fetch node → secret non-admin, context or
                  kind outside the scope → not_found (leak-free).
- save_entity link targets: missing, out of context/kind scope, or secret for
  a non-admin → the same not_found.
- save_entity idempotent replay of a node the token cannot read → the
  invalid_operation of a key spent on a different operation.
- Skill and agent-binding writes (save/update/archive) need an admin user;
  update/archive check the version first (write_gate, ADR-AZ 06aca125).

Write results carry canonicalisation hints forwarded from S1-B.
"""
from __future__ import annotations

import uuid as _uuid
from typing import Any

import asyncpg
from mcp.server.fastmcp import Context, FastMCP

from ocellio.core.nodes import archive_node, create_node_with_edges, update_node
from ocellio.domain.errors import (
    IdempotencyKeyReused,
    InvalidOperation,
    NotFound,
    VersionConflict,
)
from ocellio.domain.events import CreateNode, UpdateNode
from ocellio.embed.client import Embedder
from ocellio.ingest.validation import Violation, validate_node_write
from ocellio.mcp.enforcement import (
    McpAuthError,
    McpPermissionError,
    check_context,
    check_kind,
    is_secret,
    kind_in_scope,
    make_error_result,
    node_visible,
    require_admin,
    require_read,
    require_write,
    scoped_idempotency_key,
)
from ocellio.mcp.tools.write_gate import (
    archive_gate,
    existing_node_gate,
    save_gate,
    update_gate,
    version_conflict_result,
)
from ocellio.temporal import parse_as_of


def _is_uuid(value: str) -> bool:
    try:
        _uuid.UUID(str(value))
        return True
    except (ValueError, TypeError, AttributeError):
        return False
from ocellio.mcp.formatting import edge_to_dict, node_to_full, node_to_write_result, props_to_obj
from ocellio.mcp.server import _resolve_auth_from_ctx


async def _fetch_node(conn: asyncpg.Connection, node_id: str) -> dict | None:
    row = await conn.fetchrow(
        "SELECT id, kind, title, body, properties, context, status, "
        "confidence, version, created_at, created_by, updated_at, updated_by "
        "FROM nodes WHERE id = $1",
        node_id,
    )
    return dict(row) if row else None


def _validate_handoff(canonical_kind: str | None, properties: dict,
                      part_of: str | None) -> str | None:
    """Wave 1 #5a — handoff-fact validation (v1 handoff_validation.ts).
    Takes the CANONICAL kind so an alias ('Fact') cannot dodge the gate.
    Returns an error message, or None when valid / not a handoff fact."""
    if (canonical_kind or "").strip().lower() != "fact":
        return None
    if properties.get("session_type") != "handoff":
        return None
    for field in ("session_date", "session_id", "agent_id"):
        val = properties.get(field)
        if val is None:
            return f'handoff-facts require attribute "{field}"'
        if not isinstance(val, str) or not val.strip():
            return f'attribute "{field}" must be a non-empty string'
    if parse_as_of(properties["session_date"]) is None:
        return ('attribute "session_date" must be a valid ISO date '
                f'(YYYY-MM-DD or RFC 3339), got "{properties["session_date"]}"')
    # git_branch is optional, but when present it must be a string (v1 parity).
    gb = properties.get("git_branch")
    if gb is not None and not isinstance(gb, str):
        return ('attribute "git_branch" must be a string when set, '
                f"got {type(gb).__name__}")
    if not part_of:
        return ("handoff-facts require a part_of edge to an active project "
                "entity — pass part_of to save_entity")
    return None


def _contract_hints(violations: list[Violation]) -> list[dict[str, str]]:
    """Warn mode of the shared write-boundary gate: an MCP write still
    proceeds and reports each contract violation as a hint (the webhook path
    rejects with 422 instead)."""
    return [
        {"kind": "contract_violation", "field": v.field, "message": v.message}
        for v in violations
    ]


def _update_contract_hints(kind: str | None, resulting_properties: Any
                           ) -> list[dict[str, str]]:
    """F011: judge the properties an update LEAVES on the node, not the ones
    it sent — a patch delta without the commit's untouched sha is no missing
    sha. An update carries no edges, so required_edge_missing would fire on
    every update of a kind with required edges (commit → implements) and is
    dropped; edges are checked where they are written, in save_entity.

    An idempotent replay hands back the row as stored now, and a legacy row
    edited by SQL can hold a non-object there. validate_node_write cannot
    read that (.get on a list), and the call would die with a bare SDK error,
    so the shape itself is reported."""
    if not isinstance(resulting_properties, dict):
        return [{"kind": "contract_violation", "field": "properties",
                 "message": ("stored properties are not a JSON object "
                             f"({type(resulting_properties).__name__}); "
                             "send the full object via properties")}]
    violations = validate_node_write(kind, resulting_properties, [])
    return _contract_hints(
        [v for v in violations if v.code != "required_edge_missing"])


def register(mcp: FastMCP, pool: asyncpg.Pool, embedder: Embedder) -> None:

    # -----------------------------------------------------------------------
    # save_entity
    # -----------------------------------------------------------------------

    @mcp.tool(description=(
        "Create a new node in the knowledge graph. "
        "Returns the created node with version=1 and canonicalisation hints. "
        "Hints with kind='auto_mapped' mean the value was silently rewritten; "
        "'near_match' means a similar label already exists. "
        "Atomic link-on-create: pass part_of (project id) and/or related "
        "[{to_id, relation}, …] to create the node and its edges in ONE "
        "transaction — a failing edge rolls everything back. "
        "Handoff-facts (kind=fact, properties.session_type='handoff') require "
        "session_date/session_id/agent_id and a part_of project. "
        "Skills (kind=skill) and the agent binding properties.agent_user_id "
        "are written only by admin users."
    ))
    async def save_entity(
        title: str,
        context: str,
        ctx: Context,
        kind: str | None = None,
        body: str | None = None,
        properties: dict | None = None,
        part_of: str | None = None,
        related: list[dict] | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        """
        Create a new node, optionally linking it atomically.

        Args:
            title:           Node title (required).
            context:         Context namespace (required).
            kind:            Optional entity kind.
            body:            Optional body text.
            properties:      Optional properties dict.
            part_of:         Optional entity id — creates a part_of edge.
            related:         Optional [{to_id, relation}, …] — additional edges,
                             created atomically with the node.
            idempotency_key: Optional idempotency key for deduplication.
        """
        try:
            auth = await _resolve_auth_from_ctx(ctx, pool)
        except McpAuthError as exc:
            return make_error_result(exc.domain_code, str(exc))

        scope = auth.scope
        # No raw context/kind scope check here (ADR 2026-07-02, F040): scope is
        # enforced on the RESOLVED values below, so every surface form that
        # resolves into the scope is allowed. The raw secret gate stays — a
        # non-admin may not even ask for a secret-looking kind.
        try:
            require_write(scope)
            if is_secret(kind):
                require_admin(scope)
        except McpPermissionError as exc:
            return make_error_result("permission_denied", str(exc))

        props = properties or {}

        # Wave 1 #1: normalise the requested edges (part_of first). Validate
        # ids as UUIDs up front so a malformed id yields a clean envelope, not
        # an asyncpg DataError (and stays leak-free: same not_found as missing).
        edge_specs: list[dict] = []
        if part_of:
            edge_specs.append({"to_id": str(part_of), "relation": "part_of"})
        for item in related or []:
            if not isinstance(item, dict) or not item.get("to_id") \
                    or not item.get("relation"):
                return make_error_result(
                    "invalid_argument",
                    "related items need {to_id, relation}")
            edge_specs.append({"to_id": str(item["to_id"]),
                               "relation": str(item["relation"])})
        for spec in edge_specs:
            if not _is_uuid(spec["to_id"]):
                return make_error_result(
                    "not_found", f"link target {spec['to_id']} not found")

        # Canonicalise context AND kind before enforcement + handoff validation
        # so an alias ('Fact') cannot bypass it. resolve_label layers 1–3 are
        # side-effect-free.
        canonical_kind = kind
        from ocellio.canon.resolve import resolve_label
        async with pool.acquire() as conn:
            canonical_context = (await resolve_label(
                conn, "context", context, strict=True)).canonical
            if kind is not None:
                canonical_kind = (await resolve_label(
                    conn, "kind", kind, strict=False)).canonical

        # ADR 2026-07-02 (token scopes are canonical) + prod-audit M3: the node
        # is persisted under the RESOLVED canonical values, so this is the one
        # context/kind scope check. An alias or canonical redirect cannot land a
        # write in a context/kind the token was never granted
        # ('credentials'->'secret' cannot dodge the admin gate; a context surface
        # that resolves out of scope is rejected). The denial names the RAW
        # argument: the resolved one would reveal whether a surface form maps to
        # an existing foreign context/kind and how it is spelled.
        try:
            check_context(scope, canonical_context, shown=context)
            check_kind(scope, canonical_kind, shown=kind)
            if is_secret(canonical_kind):
                require_admin(scope)
        except McpPermissionError as exc:
            return make_error_result("permission_denied", str(exc))
        denied = await save_gate(pool, auth, kind, canonical_kind, props)
        if denied is not None:
            return denied

        # Wave 1 #5a: handoff-fact validation before anything is written.
        handoff_error = _validate_handoff(canonical_kind, props, part_of)
        if handoff_error:
            return make_error_result("handoff_validation_failed", handoff_error)

        # Pre-check link targets: existence, scope, secret gate, and (for
        # handoffs) the active-project rule — all before the transaction. A
        # missing, out-of-scope, out-of-kind, or (for non-admins) secret
        # target collapses to the SAME not_found envelope: existence is never
        # signalled (mirrors get_entity FIX C/D).
        if edge_specs:
            is_handoff = (props.get("session_type") == "handoff"
                          and (canonical_kind or "").strip().lower() == "fact")
            async with pool.acquire() as conn:
                for spec in edge_specs:
                    target = await conn.fetchrow(
                        "SELECT kind, status, context FROM nodes "
                        "WHERE id = $1::uuid", spec["to_id"])
                    missing = make_error_result(
                        "not_found", f"link target {spec['to_id']} not found")
                    if target is None:
                        return missing
                    try:
                        check_context(scope, target["context"])
                    except McpPermissionError:
                        return missing
                    if not kind_in_scope(scope, target["kind"]):
                        return missing
                    if is_secret(target["kind"]) and scope.permission != "admin":
                        return missing
                    if spec["relation"] == "part_of" and part_of \
                            and spec["to_id"] == str(part_of) and is_handoff:
                        if (target["kind"] or "") != "project":
                            return make_error_result(
                                "handoff_validation_failed",
                                "part_of target must be a project entity, "
                                f"got kind={target['kind']}")
                        if target["status"] == "archived":
                            return make_error_result(
                                "handoff_validation_failed",
                                f"part_of project {part_of} is archived; "
                                "point handoff at an active project")

        # Shared write-boundary gate (warn mode for MCP): contract violations
        # become hints; the write still proceeds. No-op for kinds without a contract.
        contract_hints = _contract_hints(
            validate_node_write(canonical_kind, props, edge_specs))

        cmd = CreateNode(
            title=title,
            kind=kind,
            body=body,
            properties=props,
            context=context,
            idempotency_key=scoped_idempotency_key(auth.user_id, idempotency_key),
        )
        try:
            result = await create_node_with_edges(
                pool, cmd, edge_specs, actor=auth.actor_id)
        except NotFound as exc:
            # Edge target vanished between pre-check and write — the whole
            # transaction (node included) rolled back.
            return make_error_result("link_failed", str(exc))
        except IdempotencyKeyReused:
            # Name the caller's own key, not its stored mcp:<user>: form.
            return make_error_result(
                "invalid_operation", str(IdempotencyKeyReused(idempotency_key)))
        except InvalidOperation as exc:
            # Cross-op idempotency-key collision (prod-audit B3) — surface it
            # loudly instead of silently dropping or phantom-inserting.
            return make_error_result("invalid_operation", str(exc))
        except Exception as exc:
            return make_error_result("internal_error", str(exc))

        # Idempotent replay: the key matched an earlier node_created and the
        # core hands back THAT node. Keys are global, so it may be anyone's —
        # the checks above ran on this caller's arguments, not on the stored
        # node. A replay the token could not read (get_entity: not_found) is
        # answered like a key spent on a different operation: the key is
        # taken, the node stays hidden, nothing was written.
        if result.get("replayed") and not node_visible(
                scope, result.get("kind"), result["context"]):
            return make_error_result(
                "invalid_operation", str(IdempotencyKeyReused(idempotency_key)))

        return {
            "node": node_to_write_result(result),
            "edges": [edge_to_dict(e) for e in result.get("edges", [])],
            "hints": contract_hints + result.get("hints", []),
            # Authoritative replay flag from inside the write txn (not a racy
            # pre-probe): True only when the idempotency key matched.
            "idempotent_hit": bool(result.get("replayed")),
        }

    # -----------------------------------------------------------------------
    # update_entity
    # -----------------------------------------------------------------------

    @mcp.tool(description=(
        "Patch an existing node field by field (optimistic-locking write): "
        "each of title/body/properties you pass replaces its current value, "
        "each you omit is kept. "
        "properties REPLACES the whole object — read it first (get_entity), "
        "send the full merged dict; {} clears all keys; omit to keep current. "
        "properties_patch MERGES instead: each top-level key you send "
        "overwrites the stored one, a null value deletes its key, keys you "
        "leave out stay; shallow — a nested object is replaced, not merged; "
        "{} leaves properties unchanged (the update still bumps the "
        "version). "
        "Pass properties or properties_patch, not both. "
        "When either writes properties, the kind contract is checked on the "
        "resulting properties; violations come back as contract_violation "
        "hints and the write still happens. "
        "Requires expected_version to prevent lost updates. "
        "Changing a skill needs an admin user, and so does any "
        "properties_patch naming properties.agent_user_id (even with its "
        "current value) or a properties replacement that adds, changes or "
        "removes it. "
        "Returns the updated node with new version and any canonicalisation hints."
    ))
    async def update_entity(
        id: str,
        expected_version: int,
        ctx: Context,
        title: str | None = None,
        body: str | None = None,
        properties: dict | None = None,
        properties_patch: dict | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        """
        Patch an existing node field by field; properties either as a whole
        (properties) or key by key (properties_patch). F006: agents lost keys
        by sending only the changed one in properties. A property write runs
        the kind-contract warn gate on the resulting properties (F011).

        Args:
            id:               Node UUID (required).
            expected_version: Current version for optimistic locking (required).
            title:            New title (omit to keep current).
            body:             New body (omit to keep current).
            properties:       REPLACES the whole properties object — read it
                              first (get_entity), send the full merged dict;
                              {} clears all keys; omit to keep current.
            properties_patch: MERGES into the stored properties — top-level
                              keys overwrite, a null value deletes its key,
                              omitted keys stay; shallow (nested objects are
                              replaced whole); {} leaves properties
                              unchanged (the update still bumps the
                              version). Not together with properties.
            idempotency_key:  Optional idempotency key.
        """
        try:
            auth = await _resolve_auth_from_ctx(ctx, pool)
        except McpAuthError as exc:
            return make_error_result(exc.domain_code, str(exc))

        scope = auth.scope
        try:
            require_write(scope)
        except McpPermissionError as exc:
            return make_error_result("permission_denied", str(exc))

        # UpdateNode refuses the pair too; checking here answers with a clean
        # invalid_argument envelope before any read, not a ValidationError.
        if properties is not None and properties_patch is not None:
            return make_error_result(
                "invalid_argument",
                "pass properties (replace) or properties_patch (merge), "
                "not both")

        async with pool.acquire() as conn:
            node = await _fetch_node(conn, id)

        if node is None:
            return make_error_result("not_found", f"node {id} not found")

        denied = existing_node_gate(scope, node, id) or await update_gate(
            pool, auth, node, expected_version,
            properties=properties, properties_patch=properties_patch)
        if denied is not None:
            return denied

        cmd = UpdateNode(
            id=id,
            expected_version=expected_version,
            title=title,
            body=body,
            properties=properties,
            properties_patch=properties_patch,
            idempotency_key=scoped_idempotency_key(auth.user_id, idempotency_key),
        )
        try:
            result = await update_node(pool, cmd, actor=auth.actor_id)
        except VersionConflict as exc:
            return version_conflict_result(exc)
        except NotFound as exc:
            return make_error_result("not_found", str(exc))
        except IdempotencyKeyReused:
            return make_error_result(
                "invalid_operation", str(IdempotencyKeyReused(idempotency_key)))
        except InvalidOperation as exc:
            # The caller can act on it (a patch onto non-object properties, a
            # reused idempotency key) — as in save_entity, not internal_error.
            return make_error_result("invalid_operation", str(exc))
        except Exception as exc:
            return make_error_result("internal_error", str(exc))

        # F011: warn gate on property writes only (Task 06a7ef74). A title or
        # body edit, and an empty patch that names no key, leave properties as
        # they were (core skips {}), so there is nothing new to judge.
        writes_properties = properties is not None or bool(properties_patch)
        contract_hints: list[dict[str, str]] = []
        if writes_properties:
            contract_hints = _update_contract_hints(
                result["kind"], props_to_obj(result["properties"]))
        return {
            "node": node_to_write_result(result),
            "hints": contract_hints + result.get("hints", []),
            "idempotent_hit": False,
        }

    # -----------------------------------------------------------------------
    # archive_entity
    # -----------------------------------------------------------------------

    @mcp.tool(description=(
        "Soft-delete a node (sets status='archived'). "
        "Requires expected_version. Edges remain but are flagged via valid_to. "
        "Archiving a skill or a node with properties.agent_user_id needs an "
        "admin user."
    ))
    async def archive_entity(
        id: str,
        expected_version: int,
        ctx: Context,
    ) -> dict:
        """
        Archive (soft-delete) a node.

        Args:
            id:               Node UUID (required).
            expected_version: Current version for optimistic locking (required).
        """
        try:
            auth = await _resolve_auth_from_ctx(ctx, pool)
        except McpAuthError as exc:
            return make_error_result(exc.domain_code, str(exc))

        scope = auth.scope
        try:
            require_write(scope)
        except McpPermissionError as exc:
            return make_error_result("permission_denied", str(exc))

        async with pool.acquire() as conn:
            node = await _fetch_node(conn, id)

        if node is None:
            return make_error_result("not_found", f"node {id} not found")

        denied = existing_node_gate(scope, node, id) or await archive_gate(
            pool, auth, node, id, expected_version)
        if denied is not None:
            return denied

        try:
            result = await archive_node(pool, id, expected_version, actor=auth.actor_id)
        except VersionConflict as exc:
            return version_conflict_result(exc)
        except NotFound as exc:
            return make_error_result("not_found", str(exc))
        except Exception as exc:
            return make_error_result("internal_error", str(exc))

        from ocellio.mcp.formatting import _coerce
        return {
            "id": _coerce(result["id"]),
            "status": result["status"],
            "version": result["version"],
        }

    # -----------------------------------------------------------------------
    # get_entity
    # -----------------------------------------------------------------------

    @mcp.tool(description=(
        "Fetch a single node by ID. Returns full body (no truncation). "
        "Secret nodes return not_found for non-admin tokens (leak-free)."
    ))
    async def get_entity(
        id: str,
        ctx: Context,
    ) -> dict:
        """
        Fetch a single node by ID.

        Args:
            id: Node UUID (required).
        """
        try:
            auth = await _resolve_auth_from_ctx(ctx, pool)
        except McpAuthError as exc:
            return make_error_result(exc.domain_code, str(exc))

        scope = auth.scope
        try:
            require_read(scope)
        except McpPermissionError as exc:
            return make_error_result("permission_denied", str(exc))

        async with pool.acquire() as conn:
            node = await _fetch_node(conn, id)

        if node is None:
            return make_error_result("not_found", f"node {id} not found")

        # Secret gate: non-admin gets not_found (never acknowledge existence).
        if is_secret(node.get("kind")) and scope.permission != "admin":
            return make_error_result("not_found", f"node {id} not found")

        # FIX D: cross-context existence leak — collapse to not_found (not permission_denied)
        # so callers cannot distinguish "exists but out of scope" from "does not exist".
        try:
            check_context(scope, node["context"])
        except McpPermissionError:
            return make_error_result("not_found", f"node {id} not found")

        # FIX C: scope.kinds — after fetching, if kind is outside token's allowed kinds,
        # return not_found (same envelope as secret/missing to prevent kind existence leak).
        if not kind_in_scope(scope, node.get("kind")):
            return make_error_result("not_found", f"node {id} not found")

        return node_to_full(node)
