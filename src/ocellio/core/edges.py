import json
import asyncpg
from ocellio.core.event_store import append_event
from ocellio.domain.events import CreateEdge, Event
from ocellio.domain.errors import IdempotencyKeyReused, NotFound
from ocellio.domain.ids import new_id
from ocellio.canon.relations import canonical_relation
from ocellio.canon.resolve import Hint, resolve_label
from ocellio.canon.registry import observe, register_value

_COLS = ("id, src_id, dst_id, label, properties, context, valid_from, "
         "valid_to, source, confidence, version, created_at, created_by, "
         "last_event_seq")


def _row(r): return dict(r) if r is not None else None


async def create_edge_in_conn(conn: asyncpg.Connection, cmd: CreateEdge,
                              actor: str, source: str = "agent") -> dict:
    """Edge write inside the caller's transaction — shared by create_edge and
    the atomic node+edges path (save_entity link-on-create, wave 1 #1)."""
    eid = new_id()
    # FR-5: synonyms under one name; an inverse name becomes its forward
    # relation with src and dst swapped (canon.relations).
    label_in, reversed_ = canonical_relation(cmd.label)
    src_id, dst_id = (cmd.dst_id, cmd.src_id) if reversed_ else (cmd.src_id, cmd.dst_id)
    ctx = await resolve_label(conn, "context", cmd.context, strict=True)
    lbl = await resolve_label(conn, "label", label_in, strict=False)
    hints = [*ctx.hints, *lbl.hints]
    if label_in != cmd.label:
        hints.insert(0, Hint("label", cmd.label, "auto_mapped", label_in))
    if reversed_:
        hints.insert(1, Hint("label", cmd.label, "direction_reversed",
                             f"{label_in}: src and dst swapped"))
    label_val = lbl.canonical
    event = Event(
        id=new_id(), event_type="edge_created", target="edge",
        target_id=eid,
        payload={"src_id": str(src_id), "dst_id": str(dst_id),
                 "label": label_val, "properties": cmd.properties},
        context=ctx.canonical, actor=actor, source=source,
        confidence=cmd.confidence,
        idempotency_key=cmd.idempotency_key)
    seq = await append_event(conn, event)
    # Cross-op idempotency guard (prod-audit B3): append_event dedupes on a
    # GLOBAL idempotency_key, so a returned seq can belong to a DIFFERENT
    # op/target (e.g. a node_created whose key is reused here). Without this
    # check the existence-probe below misses (target_id is a node id, not an
    # edge id) and we INSERT a phantom edge backed by a non-edge event —
    # rebuild never replays it (live != rebuild) and revert cannot invert it.
    # Mirror the update_node guard: only a genuine edge_created replay proceeds.
    matched = await conn.fetchrow(
        "SELECT id, event_type FROM events WHERE seq = $1", seq)
    if matched["id"] != event.id and matched["event_type"] != "edge_created":
        raise IdempotencyKeyReused(cmd.idempotency_key)
    # Idempotent replay: resolve via the original event's target_id —
    # last_event_seq is non-unique and advances with later events, so
    # a seq lookup would miss and insert a phantom row.
    existing = await conn.fetchrow(
        f"SELECT {_COLS} FROM edges "
        f"WHERE id = (SELECT target_id FROM events WHERE seq = $1)",
        seq)
    if existing is not None:
        return {**_row(existing), "hints": [h.__dict__ for h in hints]}
    try:
        row = await conn.fetchrow(
            f"""INSERT INTO edges
                  (id, src_id, dst_id, label, properties, context,
                   source, confidence, version, created_by, last_event_seq)
                VALUES ($1,$2,$3,$4,$5::jsonb,$6,$7,$8,1,$9,$10)
                RETURNING {_COLS}""",
            eid, src_id, dst_id, label_val,
            json.dumps(cmd.properties), ctx.canonical, source,
            cmd.confidence, actor, seq)
    except asyncpg.ForeignKeyViolationError:
        raise NotFound("src or dst node not found")
    await observe(conn, "relation", label_val)
    await register_value(conn, "context", ctx.canonical)
    await register_value(conn, "label", label_val)
    return {**_row(row), "hints": [h.__dict__ for h in hints]}


async def create_edge(pool: asyncpg.Pool, cmd: CreateEdge, actor: str,
                      source: str = "agent") -> dict:
    async with pool.acquire() as conn:
        async with conn.transaction():
            return await create_edge_in_conn(conn, cmd, actor, source)


async def invalidate_edge_in_conn(conn: asyncpg.Connection, edge_id, actor: str,
                                  source: str = "agent") -> dict:
    current = await conn.fetchrow(
        f"SELECT {_COLS} FROM edges WHERE id = $1 FOR UPDATE", edge_id)
    if current is None:
        raise NotFound(f"edge {edge_id} not found")
    event = Event(
        id=new_id(), event_type="edge_invalidated", target="edge",
        target_id=edge_id,
        payload={"pre_image": {"valid_to": None}},
        context=current["context"], actor=actor, source=source)
    seq = await append_event(conn, event)
    row = await conn.fetchrow(
        f"UPDATE edges SET valid_to = now(), version = version + 1, "
        f"last_event_seq = $1 WHERE id = $2 RETURNING {_COLS}",
        seq, edge_id)
    return _row(row)


async def invalidate_edge(pool: asyncpg.Pool, edge_id, actor: str) -> dict:
    async with pool.acquire() as conn:
        async with conn.transaction():
            return await invalidate_edge_in_conn(conn, edge_id, actor)
