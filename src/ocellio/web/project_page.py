"""Project detail v3 (spec 2026-09-29 §5.4): four stat cards, edge explorer,
compact history. Read-only; the visit marker is only read (B1).

One event resolution per request (plan A3): stat 1, the history and the
project membership for explorer and cross edges come from the same
``resolve_events``. Stat 1 counts number AND subline from the same feed rows
of the project since the marker (``fresh_own``) — like "+n new" of the list and the
tile badge; edges that another project draws onto this one appear there
in its feed and here only as "+n link from outside" (review RC: otherwise the
card read like a contradiction next to the explorer filter "New since you").
Stat 2 counts the explorer filter "Between projects" — the B5 rule of
``cross_project_edges(project_id=…)`` (spec §5.1 no. 2) over the
candidates the explorer holds anyway, including neighbour projects; no
second scan of all edges of the graph.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

import asyncpg

from ocellio.web.i18n import N_, ngettext
from ocellio.web.i18n import gettext as _
from ocellio.web.edge_data import EXPLORER_MODES, EXPLORER_PAGE, edge_explorer
from ocellio.web.ledger_data import freshness
from ocellio.web.project_sets import touches_project
from ocellio.web.project_data import moved_at
from ocellio.web.pulse_feed_view import day_sections, decorate
from ocellio.web.pulse_side import int_text
from ocellio.web.pulse_data import (
    ResolvedEvents,
    condense,
    filter_events,
    marker_since,
)

# Segment pills of the explorer (spec §5.4), order fixed.
# Labels are English keys, translated on use (task 06b09311).
KANTEN_PILLS: tuple[tuple[str, str], ...] = (
    ("alle", N_("All")), ("cross", N_("Between projects")), ("neu", N_("New since you")),
    ("curator", N_("By the curator")))
# "load more" grows in steps of 50, at most up to here (a page
# never renders more rows).
KANTEN_MAX = 1000
# Compact history: at most this many groups, the rest in the Pulse.
FEED_GROUPS = 8
# Explorer rows visible first: ten on the phone, 15 on desktop (acceptance a43,
# question 1) — "show N more edges" reveals the rest of the page via :target
# (explorer.css) so the history does not start three screens further down.
KANTEN_FIRST_PHONE = 10
KANTEN_FIRST_DESK = 15


def edges_mode(raw: str | None) -> str:
    return raw if raw in EXPLORER_MODES else "alle"


def edges_limit(raw: str | None) -> int:
    """``?n=`` → row count in steps of 50 between 50 and ``KANTEN_MAX``."""
    try:
        n = int(raw or EXPLORER_PAGE)
    except ValueError:
        n = EXPLORER_PAGE
    return min(max(EXPLORER_PAGE, n // EXPLORER_PAGE * EXPLORER_PAGE), KANTEN_MAX)


def edges_href(project_id: str, *, mode: str, n: int | None = None) -> str:
    """Link to the explorer with filter (default "alle" without a param) and anchor.
    With ``n`` ("load more") it targets ``#kanten-alle``: the card is
    the :target that lifts the ten-row rule on the phone (explorer.css) —
    otherwise the reloaded page would again show only ten rows."""
    params: list[tuple[str, str]] = []
    if mode != "alle":
        params.append(("kanten", mode))
    if n:
        params.append(("n", str(n)))
    query = "?" + urlencode(params) if params else ""
    anchor = "kanten-alle" if n else "kanten"
    return f"/projects/{project_id}{query}#{anchor}"


# Line above the explorer rows: number in the filter, then the new ones among them.
def _caption_lead(mode: str, n: int) -> str:
    if mode == "cross":
        return ngettext("%(num)s edge between projects", "%(num)s edges between projects", n)
    if mode == "neu":
        return ngettext("%(num)s edge new since you", "%(num)s edges new since you", n)
    if mode == "curator":
        return ngettext("%(num)s edge by the curator", "%(num)s edges by the curator", n)
    return ngettext("%(num)s edge", "%(num)s edges", n)


def edges_caption(mode: str, total: int, fresh: int) -> dict[str, str | None] | None:
    """"6 edges between projects · 4 new since you" (acceptance a43): the number
    that counter 2 of the Pulse names as its target is visible here without scrolling.
    None without edges in the filter (then the empty hint is shown)."""
    if not total:
        return None
    lead = _caption_lead(mode, total) % {"num": total}
    return {"lead": lead,
            "fresh": _("%(n)s new since you") % {"n": fresh} if fresh and mode != "neu"
            else None}


def _card(key: str, n: int, label: str, parts: Sequence[str], tone: str, *,
          href: str, counts: bool = False, extra: str | None = None) -> dict[str, Any]:
    """One card. ``parts``: the subline in parts; ``counts``: these are
    counts — the template keeps each part together ("5 entities" never
    breaks between number and word), longer texts may wrap.
    ``extra``: a second subline (stat 1: edges from outside). ``href``:
    the target of the whole card; with 0 it stays without a link (like the counters in
    the Pulse, spec §5.1 no. 2)."""
    return {"key": key, "n": n, "n_text": int_text(n), "label": label,
            "sub": " · ".join(parts), "sub_parts": list(parts), "sub_counts": counts,
            "extra": extra, "tone": tone, "is_zero": n == 0, "href": href if n else None}


def stat_cards(*, new_rows: int, new_edges: int, new_entities: int, cross_n: int,
               neighbours: Sequence[str], blocked: int, proposals: int | None,
               project_id: str, incoming: int = 0) -> list[dict[str, Any]]:
    """The stat cards of the project page. ``proposals`` None: not an admin, the
    fourth card is dropped (like counter 4 in the Pulse). Stat 1: the number counts
    feed rows, the subline the events behind them ("from …", review RC:
    "13 · 14 new edges · 5 entities" read like a calculation error);
    ``incoming``: new edges from other projects onto this one. Targets (acceptance a43,
    question 2): "New since you" jumps to "History of this project" on the same
    page — there exactly the counted rows carry the new dot, with the same
    marker (addendum 06ac8ffb: the explorer filter lists only edges, and a
    Pulse visit would advance the marker) —, the others to the explorer
    filter "Between projects", the board and the triage of the project."""
    if new_rows or new_edges or new_entities:
        news = [ngettext("from %(num)s new edge", "from %(num)s new edges", new_edges)
                % {"num": new_edges},
                ngettext("%(num)s entity", "%(num)s entities", new_entities)
                % {"num": new_entities}]
    elif incoming:
        news = [_("no movement of its own")]
    else:
        news = [_("nothing new")]
    extra = ("+" + ngettext("%(num)s link from outside", "%(num)s links from outside",
                            incoming) % {"num": incoming}
             if incoming else None)
    cards = [
        _card("neu", new_rows, _("New since you"), news, "accent",
              href="#verlauf", counts=len(news) > 1, extra=extra),
        _card("cross", cross_n, _("Links to other projects"),
              list(neighbours) or [_("none")], "linked",
              href=edges_href(project_id, mode="cross")),
        _card("blocked", blocked, _("Blocked"),
              [_("waiting on a dependency") if blocked else _("nothing blocked")], "blocked",
              href=f"/projects/{project_id}/board"),
    ]
    if proposals is not None:
        cards.append(_card("decisions", proposals, _("Decisions"),
                           [_("open proposals in this project")], "updated",
                           href="/proposals?" + urlencode({"projekt": project_id})))
    return cards


def incoming_edges(events: Sequence[Mapping[str, Any]], project_id: str) -> list[dict[str, Any]]:
    """Edges that another (or no) project draws onto this one: their
    ``edge_created`` is in the feed of the source project, the other end is here."""
    return [e for e in events if e["event_type"] == "edge_created"
            and e.get("dst_project_id") == project_id and e["project_id"] != project_id]


def fresh_own(own: list[dict[str, Any]], *, marker: datetime | None,
              now: datetime) -> list[dict[str, Any]]:
    """The project's events after the effective marker (without a marker or with one
    too old: the whole window). Their condensed groups are exactly the
    rows that ``new_since`` counts per project ("+n new", tile badge)."""
    eff = marker_since(marker, now)
    return [e for e in own if eff is None or e["created_at"] > eff]


async def _pending_proposals(conn: asyncpg.Connection, members: set[str]) -> int:
    """Open proposals with at least one target in the project — the same rule
    as the card's target (``/proposals?projekt=``)."""
    rows = await conn.fetch("SELECT target_refs FROM proposals WHERE status = 'pending'")
    return sum(1 for r in rows if touches_project(r["target_refs"], members))


def compact_feed(events: list[dict[str, Any]], *, since: datetime | None,
                 now: datetime) -> dict[str, Any]:
    """Compact history (spec §5.4 left 2): the newest ``FEED_GROUPS``
    groups under day separators, title linked (commits external), without
    expander; the rest is in the Pulse ("whole history in the Pulse")."""
    groups = condense(events)
    shown = groups[:FEED_GROUPS]
    decorate(shown, since=since, now=now)
    for g in shown:
        first = g["items"][0] if g["items"] else None
        g["first_external"] = bool(first and first["event_type"] == "push_received")
        if first is None:
            g["first_href"] = None
        elif g["first_external"]:
            g["first_href"] = first.get("url") or None
        else:
            g["first_href"] = f"/entities/{first['target_id']}"
    return {"sections": day_sections(shown, now=now), "empty": not groups}


async def detail_view(conn: asyncpg.Connection, d: Mapping[str, Any], *,
                      resolved: ResolvedEvents, marker: datetime | None, is_admin: bool,
                      mode: str, limit: int, now: datetime) -> dict[str, Any]:
    """Template context of the v3 parts: ``stats``, ``explorer`` (with ``pills``
    and ``more_href``), ``feed`` and ``freshness`` (freshness dot in the header by
    the last movement, like the list)."""
    pid = d["id"]
    events, _projects = resolved
    proj_of = resolved.proj_of
    explorer = await edge_explorer(conn, pid, mode=mode, since=marker, is_admin=is_admin,
                                   limit=limit, proj_of=proj_of, now=now)
    own = filter_events(list(events), project_id=pid)
    fresh = fresh_own(own, marker=marker, now=now)
    incoming = incoming_edges(events, pid)
    blocked = next((c["count"] for c in d["board_cols"] if c["state"] == "blocked"), 0)
    members = ({nid for nid, sets in proj_of.sets.items() if pid in sets}
               if proj_of else set())
    stats = stat_cards(
        new_rows=len(condense(fresh)),
        new_edges=sum(1 for e in fresh if e["event_type"] == "edge_created"),
        new_entities=sum(1 for e in fresh if e["event_type"] == "node_created"),
        cross_n=explorer["counts"]["cross"], neighbours=explorer["neighbours"],
        blocked=blocked,
        proposals=await _pending_proposals(conn, members) if is_admin else None,
        project_id=pid, incoming=len(fresh_own(incoming, marker=marker, now=now)))
    shown = len(explorer["rows"])
    rest = explorer["total"] - shown
    explorer["pills"] = [{"mode": m, "label": _(label), "is_active": m == explorer["mode"],
                          "href": edges_href(pid, mode=m)} for m, label in KANTEN_PILLS]
    explorer["shown"] = shown
    explorer["more_phone"] = max(0, shown - KANTEN_FIRST_PHONE)
    explorer["more_desk"] = max(0, shown - KANTEN_FIRST_DESK)
    explorer["more_href"] = (edges_href(pid, mode=explorer["mode"], n=shown + EXPLORER_PAGE)
                             if rest > 0 and shown < KANTEN_MAX else None)
    explorer["more_label"] = (_("load all") if rest <= EXPLORER_PAGE
                              else _("load %(n)s more") % {"n": EXPLORER_PAGE})
    explorer["active_label"] = _(dict(KANTEN_PILLS)[explorer["mode"]])
    explorer["caption"] = edges_caption(explorer["mode"], explorer["total"],
                                         explorer["fresh"][explorer["mode"]])
    explorer["reset_href"] = edges_href(pid, mode="alle")
    latest = own[0]["created_at"] if own else None      # events newest first
    feed = compact_feed(own, since=marker, now=now)
    # Empty history but edges from outside: the hint leads into the explorer.
    feed["incoming_n"] = len(incoming)
    feed["incoming_href"] = edges_href(pid, mode="alle")
    return {"stats": stats, "explorer": explorer, "feed": feed,
            "freshness": freshness(moved_at(d.get("last_change"), latest), now)}
