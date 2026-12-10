"""Connection grouping + breadcrumb resolution for the entity page (UX wave A,
reworked for Puls v3 §5.5).

First sanctioned post-parity divergence from the v1 1:1 port (plexus ADR
vq4g5mb5qxsgu4gxgo0x): provenance relations get their own trail card,
incoming mentions collapse into backlinks, and the part_of ancestry feeds
the breadcrumb. Since Puls v3 (a44) the groups carry the RAW stored relation
label — no invented inverse phrases (Spec §4.3): out- and in-edges of one
relation share a group, each row shows its direction.
"""
from __future__ import annotations

from datetime import datetime

import asyncpg

from ocellio.web.i18n import N_, gettext
from ocellio.auth.scope import is_secret_kind
from ocellio.temporal import edges_active_clause

# Provenance relations render in the trail card (fetch_trail); the connections
# card folds them into their own group (a44 sign-off, q3). Inverse labels are
# first-class: superseded_by-out is the same statement as supersedes-in.
_TRAIL_KEYS = {
    ("supersedes", "in"), ("superseded_by", "out"),
    ("supersedes", "out"), ("superseded_by", "in"),
    ("derived_from", "out"), ("derived_from", "in"),
    ("triggered_by", "out"), ("triggered_by", "in"),
}

# Direct provenance edges → trail verb rows: (out verb, in verb). German UI
# (WP-4 F009); the relation itself stays in data-relation.
# English keys, translated on use (task 06b09311).
ORIGIN_VERBS = {"derived_from": (N_("derived from"), N_("basis for")),
                "triggered_by": (N_("triggered by"), N_("triggered"))}

# Incoming mentions are reverse references, not structure — collapsed at the
# bottom instead of competing with depends_on/part_of for attention.
_BACKLINK_KEYS = {("mentions", "in")}


# Relation families tint the group pill on the entity page (a44 sign-off:
# readable relation labels instead of grey mono caps). The label itself stays
# the raw stored relation (Spec §4.3); unknown relations stay neutral.
_REL_FAMILY = {
    **dict.fromkeys(("part_of", "contains", "has_version", "variant_of"), "struct"),
    **dict.fromkeys(("supersedes", "superseded_by", "derived_from", "triggered_by"), "prov"),
    **dict.fromkeys(("depends_on", "blocks"), "dep"),
    **dict.fromkeys(("implements", "executed_by", "produces", "consumes", "owned_by"), "work"),
}


# ⌘K (cmdk.js) takes the first row in the DOM per peer and reads data-phrase /
# data-relation. The card's provenance group comes before the chain, so its
# rows carry the same German, direction-dependent verb and the
# normalized relation as the chain (review a44: otherwise "superseded_by"
# without direction, and the rank of supersedes was lost).
_PROV_PHRASE: dict[tuple[str, str], tuple[str, str]] = {
    ("supersedes", "out"): (N_("supersedes"), "supersedes"),
    ("superseded_by", "in"): (N_("supersedes"), "supersedes"),
    ("supersedes", "in"): (N_("superseded by"), "supersedes"),
    ("superseded_by", "out"): (N_("superseded by"), "supersedes"),
    **{(rel, d): (verbs[0] if d == "out" else verbs[1], rel)
       for rel, verbs in ORIGIN_VERBS.items() for d in ("out", "in")},
}


def rel_family(relation: str) -> str:
    """Tint family of a relation: struct, prov, dep, work — else ``other``."""
    return _REL_FAMILY.get(relation, "other")


def _row_order(row: dict) -> tuple:
    """Outgoing before incoming, then by peer title (id breaks ties)."""
    return (row["direction"] != "out", row["peer_title"].lower(), row["peer_id"])


def group_connections(edges: list[dict]) -> dict:
    """Split edge rows into main / backlink / provenance groups for the entity
    template: one group per raw relation label (sorted by label), rows outgoing
    first, then by peer title. Since the a44 sign-off (ADR 06ac77fd, q3) the
    provenance keys count and show as well — the card folds them, the trail
    card keeps the chain. connection_count covers every row the card shows:
    each visible edge once, like the hover preview and "Well connected" (peers
    of any status). The ego and the graph panel draw active nodes only, so an
    archived predecessor counts here but is not drawn there."""
    main: dict[str, list[dict]] = {}
    back: dict[str, list[dict]] = {}
    prov: dict[str, list[dict]] = {}
    for e in edges:
        key = (e["relation"], e["direction"])
        if key in _TRAIL_KEYS:
            phrase, rel_key = _PROV_PHRASE[key]
            phrase = gettext(phrase)
            prov.setdefault(e["relation"], []).append(
                {**e, "phrase": phrase, "rel_key": rel_key})
            continue
        (back if key in _BACKLINK_KEYS else main).setdefault(e["relation"], []).append(e)

    def groups(buckets: dict[str, list[dict]]) -> list[dict]:
        return [{"rel": rel, "family": rel_family(rel), "rows": sorted(rows, key=_row_order)}
                for rel, rows in sorted(buckets.items())]

    def rows(gs: list[dict]) -> int:
        return sum(len(g["rows"]) for g in gs)

    main_groups, backlinks, provenance = groups(main), groups(back), groups(prov)
    return {"groups": main_groups, "backlink_groups": backlinks,
            "backlink_count": rows(backlinks),
            "provenance_groups": provenance, "provenance_count": rows(provenance),
            "connection_count": rows(main_groups) + rows(backlinks) + rows(provenance)}


async def fetch_breadcrumb(conn: asyncpg.Connection, node_id: str,
                           as_of: datetime | None = None) -> list[dict]:
    """part_of ancestry for the breadcrumb, root first, ≤4 hops.

    Walks ONE connected parent chain so the rendered path always exists in
    the graph: per hop the first visible parent by title is followed.
    Secret-kind candidates are skipped in favor of visible siblings — a
    secret ancestor's title, link, or anything reachable only through it
    never renders; if every parent at a hop is secret, the climb stops.
    The visited set makes the walk cycle- and self-edge-safe. is_secret_kind
    stays a Python check on purpose: its canonicalisation ('SECRET',
    'se-cret', …) has no SQL equivalent."""
    chain: list[dict] = []
    seen = {node_id}
    current = node_id
    for _ in range(4):
        rows = await conn.fetch(
            f"""SELECT n.id, n.title, n.kind
                 FROM edges e JOIN nodes n ON n.id = e.dst_id
                WHERE e.src_id = $1::uuid AND e.label = 'part_of'
                  AND {edges_active_clause("$2")}
                ORDER BY n.title""",
            current, as_of)
        parent = next((r for r in rows if str(r["id"]) not in seen
                       and not is_secret_kind(r["kind"])), None)
        if parent is None:
            break
        nid = str(parent["id"])
        seen.add(nid)
        chain.append({"id": nid, "title": parent["title"]})
        current = nid
    chain.reverse()  # root first
    return chain


# Chain hops for the trail card. "older": this entity (transitively)
# supersedes the peer; "newer": the peer supersedes this entity. The inverse
# label states the same with src/dst flipped. $2 = as_of (NULL → now).
_CHAIN_SQL = {
    "older": f"""SELECT n.id, n.title, n.kind, n.status
                  FROM edges e
                  JOIN nodes n ON n.id = CASE WHEN e.src_id = $1::uuid
                                              THEN e.dst_id ELSE e.src_id END
                 WHERE {edges_active_clause("$2")}
                   AND ((e.src_id = $1::uuid AND e.label = 'supersedes')
                     OR (e.dst_id = $1::uuid AND e.label = 'superseded_by'))
                 ORDER BY n.title, n.id""",
    "newer": f"""SELECT n.id, n.title, n.kind, n.status
                  FROM edges e
                  JOIN nodes n ON n.id = CASE WHEN e.src_id = $1::uuid
                                              THEN e.dst_id ELSE e.src_id END
                 WHERE {edges_active_clause("$2")}
                   AND ((e.dst_id = $1::uuid AND e.label = 'supersedes')
                     OR (e.src_id = $1::uuid AND e.label = 'superseded_by'))
                 ORDER BY n.title, n.id""",
}

# Direct supersedes edges per walk direction, keyed on (relation, direction)
# of the already-fetched edge rows.
_HOP1_KEYS = {
    "older": {("supersedes", "out"), ("superseded_by", "in")},
    "newer": {("supersedes", "in"), ("superseded_by", "out")},
}


async def _walk_chain(conn: asyncpg.Connection, node_id: str, direction: str,
                      seen: set[str],
                      as_of: datetime | None = None) -> list[dict]:
    """Follow the supersedes chain one connected hop at a time (≤10).
    Secret-kind candidates are skipped per hop; anything reachable only
    through a secret member never renders. The shared visited set makes
    both directions together cycle-safe."""
    chain: list[dict] = []
    current = node_id
    for _ in range(10):
        rows = await conn.fetch(_CHAIN_SQL[direction], current, as_of)
        nxt = next((r for r in rows if str(r["id"]) not in seen
                    and not is_secret_kind(r["kind"])), None)
        if nxt is None:
            break
        nid = str(nxt["id"])
        seen.add(nid)
        chain.append({"id": nid, "title": nxt["title"], "kind": nxt["kind"],
                      "status": nxt["status"]})
        current = nid
    return chain  # nearest first


def _hop1(edges: list[dict], direction: str) -> list[dict]:
    """ALL direct supersedes peers per direction, from the already-fetched
    (and secret-filtered) edge rows — a branching chain must never swallow a
    direct peer (wave B review). Sorted title-then-id for determinism; one
    row per peer — an inverse pair stored twice ("N supersedes Old" and "Old
    superseded_by N") is one statement, not a branch (Review a44)."""
    rows = [{"id": e["peer_id"], "title": e["peer_title"],
             "kind": e["peer_kind"], "status": e.get("peer_status", "active"),
             "cross_project": e.get("cross_project")}
            for e in edges
            if (e["relation"], e["direction"]) in _HOP1_KEYS[direction]]
    rows.sort(key=lambda r: (r["title"].lower(), r["id"]))
    unique: dict[str, dict] = {}
    for r in rows:
        unique.setdefault(r["id"], r)
    return list(unique.values())


async def fetch_trail(conn: asyncpg.Connection, node_id: str,
                      edges: list[dict],
                      as_of: datetime | None = None) -> dict | None:
    """Provenance trail for the entity page (UX wave B): the supersedes
    chain plus the direct derived_from / triggered_by origins and
    descendants from the already-fetched (and secret-filtered) edge rows.
    Direct peers keep the edge's ``cross_project`` (Puls v3 cross badge, set
    by entity_data.annotate_edges); transitive chain members have no direct
    edge and carry none.

    Hop 1 renders EVERY direct peer (branches included); the transitive
    walk continues from the first peer per direction only — the connected
    single chain keeps hops ≥ 2 from mixing branches (wave A lesson).
    data-trail-step markers ("prev"/"next") sit on the direct peers.
    Returns None when there is nothing to show."""
    origins: list[dict] = []
    descendants: list[dict] = []
    for e in edges:
        verbs = ORIGIN_VERBS.get(e["relation"])
        if not verbs:
            continue
        verb = verbs[0] if e["direction"] == "out" else verbs[1]
        row = {"id": e["peer_id"], "title": e["peer_title"],
               "kind": e["peer_kind"], "relation": e["relation"],
               "verb": gettext(verb),
               "cross_project": e.get("cross_project")}
        (origins if e["direction"] == "out" else descendants).append(row)
    origins.sort(key=lambda r: (r["verb"], r["title"].lower(), r["id"]))
    descendants.sort(key=lambda r: (r["verb"], r["title"].lower(), r["id"]))

    hop1_older = _hop1(edges, "older")
    hop1_newer = _hop1(edges, "newer")
    seen = {node_id} | {r["id"] for r in hop1_older + hop1_newer}
    trans_older = (await _walk_chain(conn, hop1_older[0]["id"], "older", seen,
                                     as_of)
                   if hop1_older else [])
    trans_newer = (await _walk_chain(conn, hop1_newer[0]["id"], "newer", seen,
                                     as_of)
                   if hop1_newer else [])

    if not (origins or descendants or hop1_older or hop1_newer):
        return None

    # Display order, top to bottom = oldest to newest. The primary direct
    # peer carries the keys.js step marker; non-primary directs are branches.
    older_rows: list[dict] = []
    for r in reversed(trans_older):
        older_rows.append(r)
    if hop1_older:
        older_rows.append({**hop1_older[0], "step": "prev"})
        older_rows.extend({**r, "branch": True} for r in hop1_older[1:])
    newer_rows: list[dict] = []
    if hop1_newer:
        newer_rows.append({**hop1_newer[0], "step": "next"})
        newer_rows.extend({**r, "branch": True} for r in hop1_newer[1:])
    newer_rows.extend(trans_newer)

    return {"origins": origins, "older": older_rows, "newer": newer_rows,
            "descendants": descendants}
