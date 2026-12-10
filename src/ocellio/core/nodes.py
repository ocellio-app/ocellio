import json
import logging
from typing import Any
from uuid import UUID

import asyncpg
from ocellio.core.event_store import append_event
from ocellio.core.rows import as_dict
from ocellio.domain.events import CreateNode, UpdateNode, Event
from ocellio.domain.errors import (
    IdempotencyKeyReused, InvalidOperation, NotFound, VersionConflict,
)
from ocellio.domain.ids import new_id
from ocellio.canon.resolve import resolve_label
from ocellio.canon.registry import observe, register_value
from ocellio.curator.queue import enqueue as _enqueue_curator
from ocellio.settings import settings

_log = logging.getLogger("ocellio.core.nodes")


async def _enqueue_curator_trigger(conn: asyncpg.Connection, node_id, context: str) -> None:
    """Enqueue a curator trigger AFTER the node write committed — best-effort. A
    queue failure must never roll back a committed write (ADR ocellio:06a20285);
    a missed trigger only delays the curator scan and a periodic sweep can backstop."""
    if not settings.curator_trigger_enabled:
        return
    try:
        await _enqueue_curator(conn, node_id, context)
    except Exception as exc:  # noqa: BLE001 — non-fatal: do not break the write
        _log.warning("curator enqueue failed for node %s: %r", node_id, exc)

_COLS = ("id, kind, title, body, properties, context, status, merged_into, "
         "confidence, version, created_at, created_by, updated_at, updated_by, "
         "last_event_seq")


def _row(r: asyncpg.Record | None) -> dict | None:
    return dict(r) if r is not None else None


def _resolve_properties_patch(node_id: UUID, stored: Any,
                              delta: dict[str, Any]) -> dict[str, Any]:
    """F006(b): the full properties object after applying *delta* to *stored*.

    Top level only (RFC 7396 without recursion): a key in *delta* overwrites,
    a None value deletes it, every other stored key — a stored null included —
    stays. Stored jsonb 'null' means "no properties" and merges as {}; any
    other non-object has no keys to merge into, so it fails loudly instead of
    being silently replaced."""
    if stored is None:
        stored = {}
    if not isinstance(stored, dict):
        raise InvalidOperation(
            f"node {node_id} stores properties that are not a JSON object "
            f"({type(stored).__name__}); properties_patch cannot merge into "
            "it — send the full object via properties instead")
    resolved = dict(stored)
    for key, value in delta.items():
        if value is None:
            resolved.pop(key, None)
        else:
            resolved[key] = value
    return resolved


async def _create_node_in_conn(conn: asyncpg.Connection, cmd: CreateNode,
                               actor: str, source: str = "agent") -> tuple[dict, bool]:
    """Node write inside the caller's transaction. Returns (result, replayed) —
    replayed=True means the idempotency key matched an earlier event and the
    existing row was returned (no insert, no curator trigger)."""
    nid = new_id()
    ctx = await resolve_label(conn, "context", cmd.context, strict=True)
    hints = list(ctx.hints)
    kind_val = cmd.kind
    if cmd.kind is not None:
        knd = await resolve_label(conn, "kind", cmd.kind, strict=False)
        kind_val = knd.canonical
        hints += knd.hints
    event = Event(
        id=new_id(), event_type="node_created", target="node",
        target_id=nid,
        payload={"title": cmd.title, "kind": kind_val, "body": cmd.body,
                 "properties": cmd.properties},
        context=ctx.canonical, actor=actor, source=source,
        idempotency_key=cmd.idempotency_key)
    seq = await append_event(conn, event)
    # Cross-op idempotency guard (prod-audit B3): append_event dedupes on a
    # GLOBAL idempotency_key, so a returned seq can belong to a DIFFERENT
    # op/target (e.g. an edge_created whose key is reused here). Without this
    # check the existence-probe below misses and we INSERT a phantom node
    # backed by a non-node event — rebuild never replays it (live != rebuild)
    # and revert cannot invert it. Only a genuine node_created replay proceeds.
    matched = await conn.fetchrow(
        "SELECT id, event_type FROM events WHERE seq = $1", seq)
    if matched["id"] != event.id and matched["event_type"] != "node_created":
        raise IdempotencyKeyReused(cmd.idempotency_key)
    # Idempotent replay: resolve via the original event's target_id —
    # last_event_seq is non-unique and advances with later events, so
    # a seq lookup would miss and insert a phantom row.
    existing = await conn.fetchrow(
        f"SELECT {_COLS} FROM nodes "
        f"WHERE id = (SELECT target_id FROM events WHERE seq = $1)",
        seq)
    if existing is not None:
        return {**_row(existing), "hints": [h.__dict__ for h in hints]}, True
    row = await conn.fetchrow(
        f"""INSERT INTO nodes
              (id, kind, title, body, properties, context, status,
               version, created_by, updated_by, last_event_seq)
            VALUES ($1,$2,$3,$4,$5::jsonb,$6,'active',1,$7,$7,$8)
            RETURNING {_COLS}""",
        nid, kind_val, cmd.title, cmd.body, json.dumps(cmd.properties),
        ctx.canonical, actor, seq)
    await register_value(conn, "context", ctx.canonical)
    if kind_val is not None:
        await observe(conn, "kind", kind_val)
        await register_value(conn, "kind", kind_val)
    return {**_row(row), "hints": [h.__dict__ for h in hints]}, False


async def create_node(pool: asyncpg.Pool, cmd: CreateNode, actor: str,
                      source: str = "agent") -> dict:
    async with pool.acquire() as conn:
        async with conn.transaction():
            result, replayed = await _create_node_in_conn(conn, cmd, actor, source)
        if not replayed:
            # Node committed — fire the curator trigger post-commit (best-effort).
            await _enqueue_curator_trigger(conn, result["id"], result["context"])
        return result


async def create_node_with_edges(pool: asyncpg.Pool, cmd: CreateNode,
                                 edge_specs: list[dict], actor: str,
                                 source: str = "agent") -> dict:
    """Atomic link-on-create (wave 1 #1): node + its initial edges in ONE
    transaction — a failing edge (e.g. missing target) rolls back everything,
    unlike v1's rollback-by-archive. edge_specs: [{"to_id", "relation"}, …];
    edges run src=new-node → to_id in the node's canonical context."""
    from ocellio.core.edges import create_edge_in_conn
    from ocellio.domain.events import CreateEdge

    async with pool.acquire() as conn:
        async with conn.transaction():
            result, replayed = await _create_node_in_conn(conn, cmd, actor, source)
            edges: list[dict] = []
            if not replayed:
                for spec in edge_specs:
                    ecmd = CreateEdge(
                        src_id=result["id"], dst_id=spec["to_id"],
                        label=spec["relation"], context=result["context"])
                    edge = await create_edge_in_conn(conn, ecmd, actor, source)
                    result["hints"] = result.get("hints", []) + edge.pop("hints", [])
                    edges.append(edge)
        if not replayed:
            await _enqueue_curator_trigger(conn, result["id"], result["context"])
        return {**result, "edges": edges, "replayed": replayed}


async def update_node(pool: asyncpg.Pool, cmd: UpdateNode, actor: str,
                      source: str = "agent") -> dict:
    async with pool.acquire() as conn:
        async with conn.transaction():
            current = await conn.fetchrow(
                f"SELECT {_COLS} FROM nodes WHERE id = $1 FOR UPDATE", cmd.id)
            if current is None:
                raise NotFound(f"node {cmd.id} not found")
            # The optimistic-version check is deferred until AFTER append_event (below)
            # so an idempotent replay (same key, version already advanced by the first
            # attempt) returns current state instead of raising a spurious conflict.
            pre = {"title": current["title"], "body": current["body"],
                   "properties": as_dict(current["properties"])}
            patch = {k: v for k, v in (
                ("title", cmd.title), ("body", cmd.body),
                ("properties", cmd.properties)) if v is not None}
            payload: dict[str, Any] = {"patch": patch, "pre_image": pre}
            # F006(b): merge against `pre`, read under the row lock above, so no
            # concurrent write can slip between read and merge. The event keeps
            # the RESOLVED full object in patch.properties — ops/rebuild.py and
            # core/revert.py set properties as a whole, so they replay a patch
            # unchanged and replay stays equal to live. The raw delta is
            # informational and lives outside `patch`: the web history lists
            # patch keys as the changed fields and would show properties twice.
            # An empty patch names no key, so it leaves properties alone like an
            # omitted field (the update itself still bumps the version).
            # The merge precedes append_event because the event carries its
            # result, so on a non-object row its InvalidOperation also precedes
            # the replay and version checks below — a retry or a stale version
            # gets invalid_operation, not current state / version_conflict.
            # Accepted: no writer stores such rows (CreateNode/UpdateNode take
            # dicts), only SQL can, and nothing is written either way.
            if cmd.properties_patch:
                patch["properties"] = _resolve_properties_patch(
                    cmd.id, pre["properties"], cmd.properties_patch)
                payload["properties_patch"] = cmd.properties_patch
            event = Event(
                id=new_id(), event_type="node_updated", target="node",
                target_id=cmd.id,
                payload=payload,
                context=current["context"], actor=actor, source=source,
                idempotency_key=cmd.idempotency_key)
            seq = await append_event(conn, event)
            # Idempotent replay vs. key COLLISION. append_event dedupes on a GLOBAL
            # idempotency_key index, so a returned pre-existing seq may belong to a
            # DIFFERENT entity or op. Only a genuine replay of THIS update (the matched
            # event targets this node AND is a node_updated) may short-circuit to
            # current state — returning current on any other match would SILENTLY DROP
            # this write (e.g. a key already spent on the node's create event, the
            # upsert-by-record-key migration footgun). Otherwise fail loudly. A real
            # replay must short-circuit before the version-guarded UPDATE below, which
            # would match zero rows (version already advanced) and raise a spurious
            # VersionConflict on the retry — the retry workload of the data migration.
            if cmd.idempotency_key is not None:
                matched = await conn.fetchrow(
                    "SELECT id, target_id, event_type FROM events WHERE seq = $1", seq)
                if matched["id"] != event.id:
                    if (matched["target_id"] == cmd.id
                            and matched["event_type"] == "node_updated"):
                        return _row(current)  # genuine replay of this update
                    raise IdempotencyKeyReused(cmd.idempotency_key)
            if current["version"] != cmd.expected_version:
                raise VersionConflict(cmd.id, current["version"],
                                      cmd.expected_version)
            sets, args, i = [], [], 1
            for col in ("title", "body"):
                if col in patch:
                    sets.append(f"{col} = ${i}"); args.append(patch[col]); i += 1
            if "properties" in patch:
                sets.append(f"properties = ${i}::jsonb")
                args.append(json.dumps(patch["properties"])); i += 1
            sets += ["version = version + 1", f"updated_by = ${i}",
                     f"last_event_seq = ${i+1}", "updated_at = now()"]
            args += [actor, seq]
            row = await conn.fetchrow(
                f"UPDATE nodes SET {', '.join(sets)} "
                f"WHERE id = ${i+2} AND version = ${i+3} RETURNING {_COLS}",
                *args, cmd.id, cmd.expected_version)
            if row is None:  # lost the race after FOR UPDATE released
                raise VersionConflict(cmd.id, current["version"],
                                      cmd.expected_version)
        # Node committed — fire the curator trigger post-commit (best-effort).
        await _enqueue_curator_trigger(conn, cmd.id, current["context"])
    return _row(row)


async def archive_node(pool: asyncpg.Pool, node_id, expected_version: int,
                       actor: str) -> dict:
    async with pool.acquire() as conn:
        async with conn.transaction():
            current = await conn.fetchrow(
                f"SELECT {_COLS} FROM nodes WHERE id = $1 FOR UPDATE", node_id)
            if current is None:
                raise NotFound(f"node {node_id} not found")
            if current["version"] != expected_version:
                raise VersionConflict(node_id, current["version"],
                                      expected_version)
            event = Event(
                id=new_id(), event_type="node_archived", target="node",
                target_id=node_id,
                payload={"pre_image": {"status": current["status"]}},
                context=current["context"], actor=actor, source="agent")
            seq = await append_event(conn, event)
            row = await conn.fetchrow(
                f"UPDATE nodes SET status = 'archived', version = version + 1, "
                f"updated_by = $1, last_event_seq = $2, updated_at = now() "
                f"WHERE id = $3 AND version = $4 RETURNING {_COLS}",
                actor, seq, node_id, expected_version)
            if row is None:
                raise VersionConflict(node_id, current["version"],
                                      expected_version)
    return _row(row)
