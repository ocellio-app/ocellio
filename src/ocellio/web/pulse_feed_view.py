"""Single-project feed of pulse v3 (plan B10, spec §5.1 no. 4). Read-only.

Takes the condensed groups of ONE project (``condense`` over the ONE
event resolution) and prepares them for ``_feedx.html``: by default only the
days since the marker plus two days before (the rest behind ``?alle=1``),
day separators per Europe/Berlin, new-dot after the marker, expander with
at most three entries including edge count (on the type filter all captured ones,
at most eight). ``static/feedx.js`` loads the neighbours of the entries only
on expanding (ego mode of ``/api/graph``).

Secret guardrail as everywhere: the entries come from ``resolve_events``
(secrets are already gone there); the edge count only counts edges to visible,
active peers — is_secret_kind in Python over the fetched rows.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from itertools import groupby
from typing import Any

import asyncpg

from ocellio.auth.scope import is_secret_kind
from ocellio.web import timefmt
from ocellio.web.i18n import gettext as _
from ocellio.web.i18n import ngettext
from ocellio.web.pages import _relative
from ocellio.web.pulse_data import _ENTITY_GROUPS, _ITEM_CAP, group_rest, marker_since

ITEMS_SHOWN = 3
# On the type filter ("+N weitere" leads there) the expander shows all
# entries that ``condense`` captures per group — otherwise the link would be a
# loop onto the same three entries (review a41).
ITEMS_FILTERED = _ITEM_CAP
# Default view: days with activity since the marker plus two days before.
_DAYS_BEFORE_MARKER = 2


def split_visible(groups: Sequence[dict[str, Any]], *, since: datetime | None,
                  show_all: bool) -> tuple[list[dict[str, Any]], int]:
    """(shown groups, number of hidden ones). ``since`` is the effective
    marker; without a marker or with ``?alle=1`` everything is visible."""
    if since is None or show_all:
        return list(groups), 0
    cutoff = timefmt.local_day(since) - timedelta(days=_DAYS_BEFORE_MARKER)
    shown = [g for g in groups if g["day"] >= cutoff]
    return shown, len(groups) - len(shown)


def day_sections(groups: Iterable[dict[str, Any]], *, now: datetime) -> list[dict[str, Any]]:
    """Groups (latest_at desc) under day separators "Heute"/"Gestern"/TT.MM."""
    today = timefmt.local_day(now)
    return [{"label": timefmt.day_label(day, today=today), "groups": list(gs)}
            for day, gs in groupby(groups, key=lambda g: g["day"])]


def decorate(groups: Iterable[dict[str, Any]], *, since: datetime | None,
             now: datetime) -> None:
    """Row fields in place: ``rel``, ``is_new`` (after the effective marker;
    without a marker the whole window counts as new — like the tile badge),
    ``first_title`` and ``more_n`` (further entries of the group, an entry changed
    several times counts once — ``group_rest``). ``rel``
    matches the day separator: under "Heute" relative, otherwise the time HH:MM —
    "vor 1 Tg" otherwise appeared under "Gestern" and under "27.09." at once."""
    eff = marker_since(since, now)
    today = timefmt.local_day(now)
    for g in groups:
        g["rel"] = (_relative(g["latest_at"], now) if g["day"] == today
                    else timefmt.fmt_time(g["latest_at"]))
        g["is_new"] = eff is None or g["latest_at"] > eff
        g["first_title"] = g["items"][0]["title"] if g["items"] else ""
        g["more_n"] = group_rest(g)


def _item(e: Mapping[str, Any]) -> dict[str, Any]:
    return {"id": e["target_id"], "title": e["title"], "kind": e["kind"],
            "is_push": e["event_type"] == "push_received", "is_edge": e["kind"] == "edge",
            "url": e.get("url") or "", "branch": e.get("branch") or "",
            "refs_n": e.get("refs_n", 0)}


def panel_items(group: Mapping[str, Any], *,
                limit: int = ITEMS_SHOWN) -> tuple[list[dict[str, Any]], int]:
    """(at most ``limit`` distinct entries, number of the rest). An entry
    changed several times appears once. ``extra`` ("+N weitere"):
    for entity groups (created, updated, archived) the remaining
    entities like the "+n" of the row (q9, review a43 — previously the
    expander counted events and said "+4" instead of "+2" for A,B,C,D,D,D,E),
    otherwise the events that none of the shown entries covers.
    Push entries are commits with an external link, branch and resolved refs."""
    first: dict[tuple[str, str], Mapping[str, Any]] = {}
    seen: dict[tuple[str, str], int] = {}
    for e in group["items"]:
        key = (e["target_id"], e["title"])
        first.setdefault(key, e)
        seen[key] = seen.get(key, 0) + 1
    shown = list(first)[:limit]
    if group["type_group"] in _ENTITY_GROUPS:
        rest = group.get("distinct", group["count"]) - len({k[0] for k in shown})
    else:
        rest = group["count"] - sum(seen[k] for k in shown)
    return [_item(first[k]) for k in shown], max(0, rest)


_EDGE_COUNT_SQL = """
SELECT e.src_id::text AS src, e.dst_id::text AS dst,
       s.kind AS src_kind, d.kind AS dst_kind
  FROM edges e
  JOIN nodes s ON s.id = e.src_id AND s.status = 'active'
  JOIN nodes d ON d.id = e.dst_id AND d.status = 'active'
 WHERE e.valid_to IS NULL
   AND (e.src_id = ANY($1::uuid[]) OR e.dst_id = ANY($1::uuid[]))
"""


async def item_edge_counts(conn: asyncpg.Connection, ids: Iterable[str]) -> dict[str, int]:
    """Active edges per entry to visible, active peers — ONE query for
    all shown entries; edges to secrets do not count (plan A2)."""
    wanted = sorted(set(ids))
    counts = dict.fromkeys(wanted, 0)
    if not wanted:
        return counts
    for r in await conn.fetch(_EDGE_COUNT_SQL, wanted):
        for me, peer_kind in ((r["src"], r["dst_kind"]), (r["dst"], r["src_kind"])):
            if me in counts and not is_secret_kind(peer_kind):
                counts[me] += 1
    return counts


def _edge_label(n: int) -> str:
    if n == 0:
        return _("no edges")
    return ngettext("%(num)s edge", "%(num)s edges", n) % {"num": n}


async def feed_view(conn: asyncpg.Connection, groups: list[dict[str, Any]], *,
                    since: datetime | None, now: datetime, show_all: bool,
                    type_filtered: bool = False) -> dict[str, Any]:
    """Render-ready feed: ``{sections, hidden_n, more_link}``. Each shown
    group additionally carries ``panel`` (entries, ``extra_n``, ``first_id``).
    ``type_filtered``: the feed is already on one type — the expander
    shows all captured entries, "+N weitere" is then text instead of a link."""
    eff = marker_since(since, now)
    shown, hidden = split_visible(groups, since=eff, show_all=show_all)
    decorate(shown, since=since, now=now)
    limit = ITEMS_FILTERED if type_filtered else ITEMS_SHOWN
    panels = [(g, *panel_items(g, limit=limit)) for g in shown]
    node_ids = [i["id"] for _, items, _ in panels for i in items
                if not i["is_push"] and not i["is_edge"]]
    edges = await item_edge_counts(conn, node_ids)
    for g, items, extra in panels:
        for i in items:
            if not i["is_push"]:
                # Link entries show the pair, not an edge count.
                i["edges"] = "" if i["is_edge"] else _edge_label(edges.get(i["id"], 0))
        entity = next((i["id"] for i in items if not i["is_push"]), None)
        g["panel"] = {"items": items, "extra_n": extra, "first_id": entity}
    return {"sections": day_sections(shown, now=now), "hidden_n": hidden,
            "more_link": not type_filtered}
