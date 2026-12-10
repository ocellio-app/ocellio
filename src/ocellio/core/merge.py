import json
import asyncpg
from ocellio.core.event_store import append_event
from ocellio.core.rows import as_dict
from ocellio.domain.events import Event
from ocellio.domain.errors import NotFound, InvalidOperation
from ocellio.domain.ids import new_id


async def merge_nodes(pool: asyncpg.Pool, into_id, from_id, actor: str,
                      source: str = "curator", confidence: float | None = None,
                      caused_by=None, *,
                      conn: asyncpg.Connection | None = None) -> dict:
    """Merge node `from_id` into `into_id`. Returns the updated `into` node.

    If `conn` is given, run inside the caller's transaction (so an apply can commit
    the merge AND the proposal decision atomically — a half-applied merge with the
    proposal still pending is a correctness hole). Otherwise acquire + own txn."""
    if into_id == from_id:
        raise InvalidOperation("cannot merge a node into itself")
    if conn is not None:
        return await _merge_in_conn(conn, into_id, from_id, actor, source,
                                    confidence, caused_by)
    async with pool.acquire() as c:
        async with c.transaction():
            return await _merge_in_conn(c, into_id, from_id, actor, source,
                                        confidence, caused_by)


async def _merge_in_conn(conn: asyncpg.Connection, into_id, from_id, actor: str,
                         source: str, confidence: float | None, caused_by) -> dict:
    a = await conn.fetchrow(
        "SELECT * FROM nodes WHERE id = $1 FOR UPDATE", into_id)
    b = await conn.fetchrow(
        "SELECT * FROM nodes WHERE id = $1 FOR UPDATE", from_id)
    if a is None or b is None:
        raise NotFound("merge target(s) not found")
    if a["context"] != b["context"]:
        raise InvalidOperation(
            f"cross-context merge: {a['context']} != {b['context']}")
    if a["status"] != "active" or b["status"] != "active":
        raise InvalidOperation(
            "merge requires both nodes active "
            f"(into={a['status']}, from={b['status']})")

    a_props = as_dict(a["properties"])
    b_props = as_dict(b["properties"])
    merged_props = {**b_props, **a_props}  # A wins, B fills gaps

    b_edges = await conn.fetch(
        "SELECT id, src_id, dst_id, label FROM edges "
        "WHERE valid_to IS NULL AND (src_id = $1 OR dst_id = $1)",
        from_id)
    a_sigs = {
        (r["src_id"], r["dst_id"], r["label"])
        for r in await conn.fetch(
            "SELECT src_id, dst_id, label FROM edges "
            "WHERE valid_to IS NULL AND (src_id = $1 OR dst_id = $1)",
            into_id)}

    event = Event(
        id=new_id(), event_type="node_merged", target="node",
        target_id=into_id,
        payload={
            "from_id": str(from_id),
            "pre_image": {
                "b": {"status": b["status"],
                      "merged_into": str(b["merged_into"])
                      if b["merged_into"] else None},
                "a_properties": a_props,
                "edge_ids": [str(r["id"]) for r in b_edges],
            }},
        context=a["context"], actor=actor, source=source,
        confidence=confidence, caused_by=caused_by)
    seq = await append_event(conn, event)

    for r in b_edges:
        new_src = into_id if r["src_id"] == from_id else r["src_id"]
        new_dst = into_id if r["dst_id"] == from_id else r["dst_id"]
        if (new_src, new_dst, r["label"]) in a_sigs or new_src == new_dst:
            await conn.execute(
                "UPDATE edges SET valid_to = now(), "
                "version = version + 1, last_event_seq = $1 "
                "WHERE id = $2", seq, r["id"])
        else:
            await conn.execute(
                "UPDATE edges SET src_id = $1, dst_id = $2, "
                "version = version + 1, last_event_seq = $3 "
                "WHERE id = $4", new_src, new_dst, seq, r["id"])
            a_sigs.add((new_src, new_dst, r["label"]))

    await conn.execute(
        "UPDATE nodes SET status = 'merged', merged_into = $1, "
        "version = version + 1, last_event_seq = $2, updated_at = now() "
        "WHERE id = $3", into_id, seq, from_id)
    row = await conn.fetchrow(
        "UPDATE nodes SET properties = $1::jsonb, version = version + 1, "
        "last_event_seq = $2, updated_by = $3, updated_at = now() "
        "WHERE id = $4 RETURNING *",
        json.dumps(merged_props), seq, actor, into_id)
    return dict(row)
