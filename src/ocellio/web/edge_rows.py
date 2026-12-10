"""Texts of an edge-explorer row (pulse v3 B6, spec §5.4): validity,
source, rationale and the ends including tombstones. Pure functions without a DB —
``edge_data.edge_explorer`` loads the rows, events and proposals and calls
``explorer_row`` for each row of the page.

Rationale (plan B6, best effort): curator edges via the proposal whose
``payload.applied_event_id`` is the generating event (status approved,
auto_applied or reverted); only admins see the explanation text (``explain``).
Otherwise the source of the generating event decides
(``events.source``, acceptance a43 question 4), not the actor — agents often write
via MCP with a user's token: ``agent`` → "set by an agent",
``manual``/``human`` → "set by hand", GitHub → "commit trailer
resolved" (``_SOURCE_REASON``). An ended edge
first names what ended it: revert → "undone",
edge_invalidated → "revoked", node_merged → "removed in a merge".
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from ocellio.web import timefmt
from ocellio.web.actors import actor_label
from ocellio.web.i18n import N_
from ocellio.web.i18n import gettext as _
from ocellio.web.kind_palette import kind_initial, kind_slug
from ocellio.web.pages import _relative
from ocellio.web.proposal_text import conf_pct, explain
from ocellio.web.pulse_data import project_color_idx, source_label

# All texts below are English keys, translated on use (task 06b09311).
# Proposal status → (short form for everyone, sentence after the explanation text for admins).
_CURATOR_STATE: dict[str, tuple[str, str]] = {
    "approved": (N_("approved"), N_("Approved.")),
    "auto_applied": (N_("automatic"), N_("Applied automatically.")),
    "reverted": (N_("reverted"), N_("Reverted.")),
}
# Ending event → (rationale, note after the validity).
_END: dict[str, tuple[str, str]] = {
    "revert": (N_("undone"), N_("revoked")),
    "edge_invalidated": (N_("revoked"), N_("revoked")),
    "node_merged": (N_("removed in a merge"), N_("removed")),
}
_END_UNKNOWN = (N_("ended"), N_("revoked"))
_MECHANISM = {"link": N_("link proposal")}
# Event source → rationale. agent is the default of every MCP write path
# (core/edges.py, core/nodes.py); manual, llm-inferred, computed and imported
# are set explicitly by a caller of link_entities; human exists only as a
# domain literal; github is written by the app webhook, import by the generic one.
_SOURCE_REASON: dict[str, str] = {
    "agent": N_("set by an agent"), "mcp": N_("set by an agent"),
    "manual": N_("set by hand"), "human": N_("set by hand"),
    "llm-inferred": N_("inferred by an agent"), "computed": N_("computed"),
    "imported": N_("imported"), "github": N_("commit trailer resolved"),
    "webhook": N_("webhook payload"), "import": N_("webhook payload"),
}


def when_short(dt: datetime, now: datetime) -> str:
    """"Wann" of a row: today relative ("vor 3 Std"), yesterday "gestern",
    otherwise the date (TT.MM. or TT.MM.JJJJ, Europe/Berlin)."""
    today, day = timefmt.local_day(now), timefmt.local_day(dt)
    if day == today:
        return _relative(dt, now)
    if day == today - timedelta(days=1):
        return _("yesterday")
    return timefmt.fmt_day(day, today=today)


def end_view(node_id: Any, title: str, kind: str | None, *,
             merged_into: Mapping[str, Any] | None) -> dict[str, Any]:
    """One end of the edge. ``merged_into``: the merge target of a tombstone
    (``{id, title, secret}``) — the title stays as stored, the link
    points to the target (plan B6); a secret target gets no link."""
    nid = str(node_id)
    out = {"id": nid, "title": title, "kind": kind, "kind_slug": kind_slug(kind),
           "initial": kind_initial(kind), "href": f"/entities/{nid}", "focus_id": nid,
           "tombstone": merged_into is not None, "merged_into_title": None}
    if merged_into is not None:
        target = None if merged_into["secret"] else str(merged_into["id"])
        out["merged_into_title"] = merged_into["title"] if target else None
        out["href"] = f"/entities/{target}" if target else None
        out["focus_id"] = target
    return out


def _curator_reason(prop: Mapping[str, Any] | None, *, is_admin: bool) -> str:
    curator = _("Curator")
    if prop is None:
        return curator
    state = _CURATOR_STATE.get(prop["status"])
    short, sentence = (_(state[0]), _(state[1])) if state else (prop["status"], "")
    if is_admin:
        return f"{explain(dict(prop))} {sentence}".strip()
    return f"{curator} · {conf_pct(dict(prop))} % · {short}"


def creation_reason(source: str | None, *, prop: Mapping[str, Any] | None,
                    is_admin: bool) -> str:
    """Why the edge exists — from the source of the generating event and,
    if present, the proposal. The actor does not count: "manuell" only means what was
    reported as set by hand (acceptance a43, question 4)."""
    if source == "curator":
        return _curator_reason(prop, is_admin=is_admin)
    reason = _SOURCE_REASON.get(source or "")
    return _(reason) if reason else (source_label(source) or _("unknown"))


def source_detail(source: str | None, prop: Mapping[str, Any] | None) -> str:
    """Source: the feed label plus the mechanism where it can be derived."""
    label = source_label(source) or _("unknown")
    if prop is not None:
        return f"{label} · {_(_MECHANISM.get(prop['action_type'], N_('proposal')))}"
    return label


def validity(valid_from: datetime, valid_to: datetime | None, end_type: str | None,
             *, now: datetime) -> str:
    """„since 20 Sep 18:41" / „seit 20.09. 18:41", or „… – … (revoked)"."""
    start = timefmt.fmt_datetime(valid_from, now=now)
    if valid_to is None:
        return _("since %(when)s") % {"when": start}
    note = _(_END.get(end_type or "", _END_UNKNOWN)[1])
    return f"{start} – {timefmt.fmt_datetime(valid_to, now=now)} ({note})"


def explorer_row(r: Mapping[str, Any], *, src: dict[str, Any], dst: dict[str, Any],
                 cross_side: str | None, cross_home: tuple[str, str] | None,
                 created: Mapping[str, Any] | None, ended: Mapping[str, Any] | None,
                 prop: Mapping[str, Any] | None, names: Mapping[str, str],
                 is_admin: bool, since: datetime, now: datetime) -> dict[str, Any]:
    """Render-ready row. ``r``: the edges row; ``created``/``ended``: the
    generating / ending event (None if not recorded); ``since``: the
    start of "neu" (``window_start``)."""
    actor = (created["actor"] if created else None) or r["created_by"]
    source = (created["source"] if created else None) or r["source"]
    end_type = ended["event_type"] if ended else None
    reason = creation_reason(source, prop=prop, is_admin=is_admin)
    if r["valid_to"] is not None:
        reason = f"{_(_END.get(end_type or '', _END_UNKNOWN)[0])} — {reason}"
    focus = src["focus_id"]
    cross_project = None
    if cross_home is not None:
        cross_project = {"id": cross_home[0], "title": cross_home[1],
                         "pj_idx": project_color_idx(cross_home[0])}
    return {
        "id": str(r["id"]), "label": r["label"],
        "cross": cross_side is not None, "cross_side": cross_side,
        "cross_project": cross_project, "src": src, "dst": dst,
        "actor_label": actor_label(actor, dict(names)) if actor else "—",
        "when_rel": when_short(r["created_at"], now),
        "when_label": timefmt.fmt_datetime(r["created_at"], now=now),
        "when_iso": timefmt.iso(r["created_at"]),
        "event_type": created["event_type"] if created else None,
        "seq": created["seq"] if created else None,
        "end_event": {"type": end_type, "seq": ended["seq"]} if ended else None,
        "source_detail": source_detail(source, prop),
        "valid_label": validity(r["valid_from"], r["valid_to"], end_type, now=now),
        "reason": reason,
        "is_new": r["valid_to"] is None and r["created_at"] > since,
        "is_invalid": r["valid_to"] is not None,
        "as_of_href": "/graph?" + urlencode({"as_of": timefmt.iso(r["created_at"]),
                                             "focus": focus}) if focus else None,
        "graph_href": f"/graph?focus={focus}&depth=1" if focus else None,
    }
