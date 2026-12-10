import json
from uuid import UUID
import asyncpg
from ocellio.core.event_store import append_event
from ocellio.core.rows import as_dict
from ocellio.domain.events import Event
from ocellio.domain.errors import NotFound, DomainError, InvalidOperation
from ocellio.domain.ids import new_id


async def revert_event(pool: asyncpg.Pool, target_event_id: UUID, actor: str,
                       *, conn: asyncpg.Connection | None = None):
    """Append a `revert` event and apply the inverse of the target event to
    the projection, all in one transaction.

    If `conn` is given, run inside the caller's transaction (so a proposal revert
    can commit the inverse AND the proposal's 'reverted' decision atomically).
    Otherwise acquire + own txn."""
    if conn is not None:
        await _revert_in_conn(conn, target_event_id, actor)
        return
    async with pool.acquire() as c:
        async with c.transaction():
            await _revert_in_conn(c, target_event_id, actor)


async def _revert_in_conn(conn: asyncpg.Connection, target_event_id: UUID,
                          actor: str):
    tgt = await conn.fetchrow(
        "SELECT * FROM events WHERE id = $1", target_event_id)
    if tgt is None:
        raise NotFound(f"event {target_event_id} not found")
    # GUARD 1 — Revert idempotency / replay protection
    already = await conn.fetchval(
        "SELECT 1 FROM events WHERE event_type = 'revert' "
        "AND caused_by = $1", target_event_id)
    if already:
        raise InvalidOperation(
            f"event {target_event_id} already reverted")
    # GUARD 2 — Latest-only (prevents lost-update / stale revert)
    table = "nodes" if tgt["target"] == "node" else "edges"
    cur = await conn.fetchrow(
        f"SELECT last_event_seq FROM {table} WHERE id = $1 FOR UPDATE",
        tgt["target_id"])
    if cur is None:
        raise NotFound(f"target {tgt['target_id']} not found")
    if cur["last_event_seq"] != tgt["seq"]:
        raise InvalidOperation(
            "can only revert the most recent event for this target")
    payload = as_dict(tgt["payload"])
    # GUARD 2b — Merge-aware latest-only. A node_merged event's target is the
    # surviving node "a", so GUARD 2 above locks + checks ONLY "a". But
    # _apply_inverse ALSO revives the merged-away node (from_id) and re-points /
    # revives the migrated edges (payload pre_image edge_ids). If any of those
    # was modified independently after the merge (edge invalidated, b edited or
    # re-merged), a naive revert would silently clobber that intervening change
    # (lost update). Lock every affected row and require its last_event_seq to
    # still equal the merge's seq; if ANY advanced, refuse.
    if tgt["event_type"] == "node_merged":
        affected = [("nodes", UUID(payload["from_id"]))]
        affected += [("edges", UUID(eid))
                     for eid in payload["pre_image"]["edge_ids"]]
        for tbl, rid in affected:
            r = await conn.fetchrow(
                f"SELECT last_event_seq FROM {tbl} WHERE id = $1 FOR UPDATE",
                rid)
            if r is None:
                raise NotFound(f"merge-affected {tbl[:-1]} {rid} not found")
            if r["last_event_seq"] != tgt["seq"]:
                raise InvalidOperation(
                    "cannot revert merge: an affected node or edge changed "
                    "since the merge")
    rev = Event(
        id=new_id(), event_type="revert", target=tgt["target"],
        target_id=tgt["target_id"], payload={"reverts": tgt["event_type"]},
        context=tgt["context"], actor=actor, source="agent",
        caused_by=target_event_id)
    seq = await append_event(conn, rev)
    await _apply_inverse(conn, tgt["event_type"], tgt["target_id"],
                         payload, seq)


async def _apply_inverse(conn, etype, target_id, payload, seq, ts=None):
    # `ts` binds the inverse's temporal columns. Live reverts pass ts=None →
    # COALESCE(NULL, now()) = now() (the revert txn time). A projection rebuild
    # passes the revert event's original created_at so replay reproduces the
    # live projection instead of flattening valid_to/updated_at to rebuild-time
    # (B4). now() in the live path equals that created_at (same transaction).
    if etype == "node_created":
        await conn.execute(
            "UPDATE nodes SET status = 'archived', version = version + 1, "
            "last_event_seq = $1, updated_at = COALESCE($2::timestamptz, now()) "
            "WHERE id = $3",
            seq, ts, target_id)
    elif etype == "node_archived":
        prev = payload["pre_image"]["status"]
        await conn.execute(
            "UPDATE nodes SET status = $1, version = version + 1, "
            "last_event_seq = $2, updated_at = COALESCE($3::timestamptz, now()) "
            "WHERE id = $4",
            prev, seq, ts, target_id)
    elif etype == "node_updated":
        pre = payload["pre_image"]
        await conn.execute(
            "UPDATE nodes SET title = $1, body = $2, properties = $3::jsonb, "
            "version = version + 1, last_event_seq = $4, "
            "updated_at = COALESCE($5::timestamptz, now()) WHERE id = $6",
            pre["title"], pre["body"], json.dumps(pre["properties"]), seq,
            ts, target_id)
    elif etype == "edge_created":
        await conn.execute(
            "UPDATE edges SET valid_to = COALESCE($1::timestamptz, now()), "
            "version = version + 1, last_event_seq = $2 WHERE id = $3",
            ts, seq, target_id)
    elif etype == "edge_invalidated":
        await conn.execute(
            "UPDATE edges SET valid_to = NULL, version = version + 1, "
            "last_event_seq = $1 WHERE id = $2", seq, target_id)
    elif etype == "node_merged":
        pre = payload["pre_image"]
        from_id = UUID(payload["from_id"])
        await conn.fetchrow(
            "SELECT id FROM nodes WHERE id = $1 FOR UPDATE", from_id)
        await conn.execute(
            "UPDATE nodes SET status = $1, merged_into = $2, "
            "version = version + 1, last_event_seq = $3, "
            "updated_at = COALESCE($4::timestamptz, now()) WHERE id = $5",
            pre["b"]["status"],
            UUID(pre["b"]["merged_into"]) if pre["b"]["merged_into"] else None,
            seq, ts, from_id)
        await conn.execute(
            "UPDATE nodes SET properties = $1::jsonb, version = version + 1, "
            "last_event_seq = $2, updated_at = COALESCE($3::timestamptz, now()) "
            "WHERE id = $4",
            json.dumps(pre["a_properties"]), seq, ts, target_id)
        for eid in pre["edge_ids"]:
            await conn.execute(
                "UPDATE edges SET src_id = CASE WHEN src_id = $1 THEN $2 "
                "ELSE src_id END, dst_id = CASE WHEN dst_id = $1 THEN $2 "
                "ELSE dst_id END, valid_to = NULL, version = version + 1, "
                "last_event_seq = $3 WHERE id = $4",
                target_id, from_id, seq, UUID(eid))
    else:
        raise DomainError(f"cannot revert event type {etype}")
