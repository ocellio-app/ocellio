import asyncio
import json
from uuid import UUID
import asyncpg
from ocellio.db.pool import make_pool


async def rebuild_projection(pool: asyncpg.Pool) -> None:
    """Replay the event log into fresh nodes/edges. events are untouched.
    embeddings are left truncated (re-derived in S2)."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "TRUNCATE edges, nodes, embeddings RESTART IDENTITY CASCADE")
            rows = await conn.fetch("SELECT * FROM events ORDER BY seq ASC")
            for ev in rows:
                await _apply_event(conn, ev)


async def _apply_event(conn, ev) -> None:
    et = ev["event_type"]
    p = ev["payload"] if isinstance(ev["payload"], dict) else json.loads(ev["payload"])
    seq = ev["seq"]
    tid = ev["target_id"]
    # B4: every temporal column is bound to the ORIGINAL event timestamp
    # (ev["created_at"]) instead of now(). now() at rebuild time would flatten
    # the whole projection's valid_from/valid_to/created_at/updated_at to the
    # rebuild instant, breaking every as_of query. In the live write path now()
    # equals the event's created_at (both are the same transaction_timestamp),
    # so binding created_at here reproduces the live projection bit-for-bit.
    ts = ev["created_at"]
    if et == "node_created":
        await conn.execute(
            """INSERT INTO nodes (id, kind, title, body, properties, context,
                 status, version, created_by, updated_by, created_at, updated_at,
                 last_event_seq)
               VALUES ($1,$2,$3,$4,$5::jsonb,$6,'active',1,$7,$7,$8,$8,$9)""",
            tid, p.get("kind"), p["title"], p.get("body"),
            json.dumps(p.get("properties", {})), ev["context"], ev["actor"],
            ts, seq)
    elif et == "node_updated":
        patch = p["patch"]
        sets, args, i = [], [], 1
        for col in ("title", "body"):
            if col in patch:
                sets.append(f"{col} = ${i}"); args.append(patch[col]); i += 1
        if "properties" in patch:
            sets.append(f"properties = ${i}::jsonb")
            args.append(json.dumps(patch["properties"])); i += 1
        sets += ["version = version + 1", f"last_event_seq = ${i}",
                 f"updated_at = ${i+1}"]
        args.append(seq)
        args.append(ts)
        await conn.execute(
            f"UPDATE nodes SET {', '.join(sets)} WHERE id = ${i+2}", *args, tid)
    elif et == "node_archived":
        await conn.execute(
            "UPDATE nodes SET status='archived', version=version+1, "
            "last_event_seq=$1, updated_at=$2 WHERE id=$3", seq, ts, tid)
    elif et == "edge_created":
        await conn.execute(
            """INSERT INTO edges (id, src_id, dst_id, label, properties, context,
                 source, valid_from, version, created_by, last_event_seq)
               VALUES ($1,$2,$3,$4,$5::jsonb,$6,$7,$8,1,$9,$10)""",
            tid, UUID(p["src_id"]), UUID(p["dst_id"]), p["label"],
            json.dumps(p.get("properties", {})), ev["context"], ev["source"],
            ts, ev["actor"], seq)
    elif et == "edge_invalidated":
        await conn.execute(
            "UPDATE edges SET valid_to=$1, version=version+1, "
            "last_event_seq=$2 WHERE id=$3", ts, seq, tid)
    elif et == "node_merged":
        from_id = UUID(p["from_id"])
        a_props = p["pre_image"]["a_properties"]
        b = await conn.fetchrow("SELECT properties FROM nodes WHERE id=$1", from_id)
        b_props = b["properties"] if isinstance(b["properties"], dict) else json.loads(b["properties"])
        merged = {**b_props, **a_props}
        b_edges = await conn.fetch(
            "SELECT id, src_id, dst_id, label FROM edges "
            "WHERE valid_to IS NULL AND (src_id=$1 OR dst_id=$1)", from_id)
        a_sigs = {(r["src_id"], r["dst_id"], r["label"]) for r in await conn.fetch(
            "SELECT src_id, dst_id, label FROM edges "
            "WHERE valid_to IS NULL AND (src_id=$1 OR dst_id=$1)", tid)}
        for r in b_edges:
            ns = tid if r["src_id"] == from_id else r["src_id"]
            nd = tid if r["dst_id"] == from_id else r["dst_id"]
            if (ns, nd, r["label"]) in a_sigs or ns == nd:
                await conn.execute(
                    "UPDATE edges SET valid_to=$1, version=version+1, "
                    "last_event_seq=$2 WHERE id=$3", ts, seq, r["id"])
            else:
                await conn.execute(
                    "UPDATE edges SET src_id=$1, dst_id=$2, version=version+1, "
                    "last_event_seq=$3 WHERE id=$4", ns, nd, seq, r["id"])
                a_sigs.add((ns, nd, r["label"]))
        await conn.execute(
            "UPDATE nodes SET status='merged', merged_into=$1, version=version+1, "
            "last_event_seq=$2, updated_at=$3 WHERE id=$4", tid, seq, ts, from_id)
        await conn.execute(
            "UPDATE nodes SET properties=$1::jsonb, version=version+1, "
            "last_event_seq=$2, updated_by=$3, updated_at=$4 WHERE id=$5",
            json.dumps(merged), seq, ev["actor"], ts, tid)
    elif et == "revert":
        await _apply_revert(conn, ev, seq)


async def _apply_revert(conn, ev, seq) -> None:
    reverted = await conn.fetchrow(
        "SELECT * FROM events WHERE id=$1", ev["caused_by"])
    from ocellio.core.revert import _apply_inverse
    p = reverted["payload"] if isinstance(reverted["payload"], dict) else json.loads(reverted["payload"])
    # B4: bind the inverse's temporal columns to the revert event's original
    # timestamp, not the rebuild instant (the live revert used now() == this).
    await _apply_inverse(conn, reverted["event_type"], reverted["target_id"], p,
                         seq, ts=ev["created_at"])


def main() -> None:
    async def _run():
        pool = await make_pool()
        try:
            await rebuild_projection(pool)
            print("projection rebuilt from event log")
        finally:
            await pool.close()
    asyncio.run(_run())


if __name__ == "__main__":
    main()
