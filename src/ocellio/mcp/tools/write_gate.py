"""
ocellio.mcp.tools.write_gate — the node-write gates of save_entity,
update_entity and archive_entity (ADR-AZ 06aca125 §5.1/§5.2, WP-AZ1).

Gate order on an existing node, all before core writes anything:
context → kind scope → secret (existing_node_gate) → version → skill/binding
(update_gate / archive_gate).

Skill writes and agent-binding writes need an *admin user*: users.is_admin AND
users.is_active of the user behind the token. The token's permission never
counts here — an admin user's OAuth client (never admin-scoped) may write a
skill, a bot user's token may not, whatever its permission says.

The version check decides on exactly the state a write would replace
(read version R, expected_version E):
- E > R: version_conflict here — the gate never saw the state a write would
  replace.
- E < R (update only): core answers unchanged — an idempotent replay returns
  current state, a key of another operation is invalid_operation, anything
  else version_conflict. core writes only at current = E, so nothing is
  written on this path.
- E < R (archive): version_conflict here; archive_node has no replay path.
- E = R: skill/binding is judged on the read state; a writer that changes the
  node in between makes core fail with version_conflict.
"""
from __future__ import annotations

import json
from typing import Any

import asyncpg

from ocellio.auth.scope import (
    AGENT_BINDING_KEY,
    AuthContext,
    Scope,
    agent_binding_sql,
    has_agent_binding,
    is_admin_user,
    is_skill_kind,
)
from ocellio.domain.errors import VersionConflict
from ocellio.mcp.enforcement import (
    McpPermissionError,
    check_context,
    is_secret,
    kind_in_scope,
    make_error_result,
)
from ocellio.mcp.formatting import props_to_obj

SKILL_DENIED = "skill writes require an admin user"
BINDING_DENIED = "agent binding requires an admin user"
# AUTH-04 part 2: an OAuth grant needs the consent tick on top of the admin user.
OAUTH_SKILLS_DENIED = ("this connection may not change skills or agent bindings — "
                       "reconnect the app and tick \"Also allow changing skills\" "
                       "at consent")


def existing_node_gate(scope: Scope, node: dict, node_id: str) -> dict | None:
    """Scope gate of update_entity/archive_entity on the stored node, run
    before any write. Returns the error envelope, or None to proceed.

    A node the token cannot read — foreign context, kind outside the scope,
    a secret for a non-admin — answers exactly like a missing node, as in
    get_entity (task 06abbce9, M1): a permission_denied naming the context or
    "admin permission required" would confirm that the id exists."""
    missing = make_error_result("not_found", f"node {node_id} not found")
    try:
        check_context(scope, node["context"])
    except McpPermissionError:
        return missing
    if not kind_in_scope(scope, node.get("kind")):
        return missing
    if is_secret(node.get("kind")) and not scope.is_admin():
        return missing
    return None


def version_conflict_result(exc: VersionConflict) -> dict:
    """The version_conflict envelope of update_entity and archive_entity —
    the same whether the gate or core detected the conflict."""
    return make_error_result(
        "version_conflict",
        str(exc),
        data={
            "domain_code": "version_conflict",
            "entity_id": str(exc.entity_id),
            "current_version": exc.current,
            "expected_version": exc.expected,
        },
    )


def _replaces_binding(stored: Any, new: Any) -> bool:
    """A full properties replacement is a binding write when it adds, drops
    or changes agent_user_id relative to the read state. Values compare as
    JSON, so true and 1 stay different."""
    if has_agent_binding(stored) != has_agent_binding(new):
        return True
    return has_agent_binding(stored) and (
        json.dumps(stored[AGENT_BINDING_KEY], sort_keys=True)
        != json.dumps(new[AGENT_BINDING_KEY], sort_keys=True))


async def _oauth_skills_allowed(conn: asyncpg.Connection, auth: AuthContext) -> bool:
    """AUTH-04 part 2: an ot_ bearer changes skills and agent bindings only if
    its grant carries the consent tick. Every other credential: True."""
    if auth.token_kind != "ot":
        return True
    return bool(await conn.fetchval(
        "SELECT skill_writes FROM oauth_access_tokens WHERE id = $1::uuid", auth.token_id))


async def _admin_user_gate(pool: asyncpg.Pool, auth: AuthContext, *,
                           skill: bool) -> dict | None:
    async with pool.acquire() as conn:
        if not await is_admin_user(conn, auth.user_id):
            return make_error_result("permission_denied",
                                     SKILL_DENIED if skill else BINDING_DENIED)
        if not await _oauth_skills_allowed(conn, auth):
            return make_error_result("permission_denied", OAUTH_SKILLS_DENIED)
    return None


async def proposal_skill_gate(pool: asyncpg.Pool, auth: AuthContext,
                              target_refs: list[str]) -> dict | None:
    """decide_proposal approve/revert on a proposal whose nodes include a
    skill or an agent-bound node changes skills: an ot_ bearer needs the
    consent tick (AUTH-04 part 2). The admin-user rules stay in curator.apply."""
    if auth.token_kind != "ot" or not target_refs:
        return None
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT kind, {agent_binding_sql()} AS bound FROM nodes "
            "WHERE id = ANY($1::uuid[])", list(target_refs))
        if not any(is_skill_kind(r["kind"]) or r["bound"] for r in rows):
            return None
        if await _oauth_skills_allowed(conn, auth):
            return None
    return make_error_result("permission_denied", OAUTH_SKILLS_DENIED)


async def save_gate(pool: asyncpg.Pool, auth: AuthContext, raw_kind: str | None,
                    canonical_kind: str | None, properties: Any) -> dict | None:
    """save_entity: a skill (raw or resolved kind) or properties carrying
    agent_user_id need an admin user. Runs before anything is written, so a
    refusal leaves no node, no event and no idempotency entry."""
    skill = is_skill_kind(raw_kind) or is_skill_kind(canonical_kind)
    if not skill and not has_agent_binding(properties):
        return None
    return await _admin_user_gate(pool, auth, skill=skill)


async def update_gate(pool: asyncpg.Pool, auth: AuthContext, node: dict,
                      expected_version: int, *, properties: Any,
                      properties_patch: dict | None) -> dict | None:
    """update_entity after existing_node_gate: version, then skill/binding."""
    read = node["version"]
    if expected_version > read:
        return version_conflict_result(
            VersionConflict(node["id"], read, expected_version))
    if expected_version < read:
        return None  # core answers; it cannot write at a stale version
    skill = is_skill_kind(node.get("kind"))
    # A patch naming the key is a binding write whatever its value — the gate
    # does not merge; core keeps rejecting a patch onto non-object properties.
    binding = (properties_patch is not None and AGENT_BINDING_KEY in properties_patch) or (
        properties is not None
        and _replaces_binding(props_to_obj(node.get("properties")), properties))
    if not skill and not binding:
        return None
    return await _admin_user_gate(pool, auth, skill=skill)


async def archive_gate(pool: asyncpg.Pool, auth: AuthContext, node: dict,
                       node_id: str, expected_version: int) -> dict | None:
    """archive_entity after existing_node_gate: version, then skill/binding.
    The conflict names *node_id* as sent, like archive_node does."""
    read = node["version"]
    if expected_version != read:
        return version_conflict_result(
            VersionConflict(node_id, read, expected_version))
    skill = is_skill_kind(node.get("kind"))
    if not skill and not has_agent_binding(props_to_obj(node.get("properties"))):
        return None
    return await _admin_user_gate(pool, auth, skill=skill)
