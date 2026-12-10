"""New-since-you counters and right column of the Pulse v3 (spec §5.1 no. 2 and
no. 4 right). Read-only.

Counters 1 and 3 read ``new_since`` (the ONE event resolution), counter 2 and
the block "Between projects" the same cross list from
``edge_data.cross_project_edges`` — number and list thus match.
Counter 2 targets the explorer of ONE project; its subline names this
target and the number shown there ("4 of them in Alpha", acceptance a43) — counted
by project sets like the explorer filter "Between projects".
Counter 4 and the "Review" block are an admin matter (like the inbox before).
Owner 2026-12-08 (decision 06b17bf7): the curator's proposals are work, not
settings: they left the account menu and show here as "Review", in the action
colour while something waits.

Secret guardrail: proposal targets are loaded with their kind; a secret
appears only as "(hidden)" (is_secret_kind in Python, plan A2).
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

import asyncpg

from ocellio.auth.scope import is_secret_kind
from ocellio.web.i18n import N_, current_locale, ngettext
from ocellio.web.i18n import gettext as _
from ocellio.web.project_sets import ProjectMembership
from ocellio.web.proposal_text import _merge_titles, conf_pct
from ocellio.web.pulse_data import project_color_idx

# Order of the top 3: merge before promote before the rest, within that by confidence
# desc (like the inbox before). The triage stays deliberately small (ADR 2026-08-01).
# Technical terms, the same in both languages (glossary): not translated.
PROPOSAL_LABEL: dict[str, str] = {"merge": "Merge", "promote": "Promotion", "link": "Link"}
PROPOSAL_SCAN = 200
_TOP = 3
_BETWEEN_MAX = 5
_HIDDEN = N_("(hidden)")


def int_text(n: int) -> str:
    """Integer with the thousands separator of the UI language: German
    „1.038", English "1,038" (task 06b09311; the name predates i18n)."""
    return f"{n:,}".replace(",", ".") if current_locale() == "de" else f"{n:,}"


def _counter(key: str, n: int, label: str, sub: str, href: str | None, *,
             tone: str, pj_idx: int | None = None) -> dict[str, Any]:
    # Number 0: the card stays, but without a link (spec §5.1 no. 2).
    return {"key": key, "n": n, "n_text": int_text(n), "label": label, "sub": sub,
            "href": href if n else None, "is_zero": n == 0, "tone": tone,
            "pj_idx": pj_idx}


def cross_target(top: str | None) -> str | None:
    """Target of card 2 (spec §5.1): the edge explorer of the project with the
    most new cross edges, filter "Between projects" (since a43)."""
    return f"/projects/{top}?kanten=cross#kanten" if top else None


def _cross_sub(news: Mapping[str, Any], top: Mapping[str, Any] | None) -> str:
    """Subline of card 2: with a target its title and number (the explorer shows the
    same number there above the rows), otherwise the most frequent pairs."""
    if top and news["cross_edges"]:
        if top["n"] >= news["cross_edges"]:
            return _("all in %(project)s") % {"project": top["title"]}
        return _("%(n)s of them in %(project)s") % {"n": top["n"], "project": top["title"]}
    pairs = " · ".join(f"{a} ⇄ {b}" for a, b in news["cross_pairs"])
    return pairs or _("none new")


def counters(news: Mapping[str, Any], *, proposals: Mapping[str, int] | None,
             cross_top: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """The counter cards. ``proposals``: open proposals per action_type — only
    for admins, otherwise None (then card 4 is dropped). ``cross_top``: target of
    card 2 (``cross_top``: ``{id, title, n}``). Card 1 already targets
    ``/entities?seit=besuch`` (until a45 the browse "Recently changed", newest
    first)."""
    n, ep = news["entities"], news["entity_projects"]
    if ep:
        sub = ngettext("in %(num)s project", "in %(num)s projects", ep) % {"num": ep}
    else:
        sub = _("without a project") if n else _("nothing new")
    out = [_counter("entities", n, _("New entities"), sub, "/entities?seit=besuch",
                    tone="created")]
    out.append(_counter("cross", news["cross_edges"], _("Links between projects"),
                        _cross_sub(news, cross_top),
                        cross_target(cross_top["id"] if cross_top else None),
                        tone="linked"))
    top = news["commit_top"]
    if top:
        sub = " · ".join(x for x in (top["project_title"], top["branch"]) if x)
        href = f"/pulse?projekt={top['project_id']}&typ=pushed#verlauf"
        pj_idx = project_color_idx(top["project_id"])
    else:
        sub, href, pj_idx = _("no pushes"), None, None
    out.append(_counter("commits", news["commits"], _("Commits pushed"), sub, href,
                        tone="project", pj_idx=pj_idx))
    if proposals is not None:
        total = sum(proposals.values())
        parts = [f"{proposals[k]} {PROPOSAL_LABEL.get(k, k)}"
                 for k in sorted(proposals, key=_type_rank) if proposals[k]]
        out.append(_counter("decisions", total, _("Review"),
                            " · ".join(parts) or _("nothing open"), "/proposals",
                            tone="action"))
    return out


def _new(cross_edges: Sequence[Mapping[str, Any]], start: datetime) -> list[Mapping[str, Any]]:
    return [e for e in cross_edges if e["created_at"] > start]


def cross_top(cross_edges: Sequence[Mapping[str, Any]], *, start: datetime,
              proj_of: ProjectMembership) -> dict[str, Any] | None:
    """Target of counter 2 (``cross_target``, spec §5.1): the project with the
    most new cross edges, as ``{id, title, n}``. Counted by the
    project sets of both ends (a sub-project counts towards the parent project) —
    the same rule as the explorer filter "Between projects" (``_keeps``),
    so ``n`` appears there as "n new since you". Tie: first seen
    (the list is newest first, projects sorted per edge)."""
    hits: Counter[str] = Counter()
    for e in _new(cross_edges, start):
        hits.update(sorted(proj_of.projects_of(e["src"]["id"])
                           | proj_of.projects_of(e["dst"]["id"])))
    if not hits:
        return None
    pid = max(hits, key=lambda p: hits[p])
    return {"id": pid, "title": proj_of.titles.get(pid, pid), "n": hits[pid]}


def between_rows(cross_edges: Sequence[Mapping[str, Any]], *,
                 start: datetime) -> list[Mapping[str, Any]]:
    """Block "Between projects": new cross edges since the start of the window,
    newest first, at most five. Empty → block is dropped."""
    return _new(cross_edges, start)[:_BETWEEN_MAX]


def _type_rank(action_type: str) -> tuple[int, str]:
    order = list(PROPOSAL_LABEL)
    return (order.index(action_type) if action_type in order else len(order), action_type)


def proposal_short(p: Mapping[str, Any]) -> str:
    """Short text of a decision: „Merge: A ⇥ B", „Promotion: A", „Link: A ↔ B"."""
    kind = p.get("action_type")
    targets = p.get("targets") or []
    if kind == "merge":
        src, into = _merge_titles(dict(p))
        return f"Merge: {src} ⇥ {into}"
    if kind == "promote":
        name = (p.get("payload") or {}).get("name") or _("(unknown)")
        return f"Promotion: {name}"
    titles = [t.get("title") or _("(unknown)") for t in targets[:2]]
    if kind == "link" and len(titles) == 2:
        return f"Link: {titles[0]} ↔ {titles[1]}"
    label = PROPOSAL_LABEL.get(kind or "", kind or "?")
    return f"{label}: {' ↔ '.join(titles)}"


async def _attach_visible_targets(conn: asyncpg.Connection, props: list[dict]) -> None:
    ids = {UUID(str(r)) for p in props for r in p["target_refs"]}
    rows = {}
    if ids:
        rows = {r["id"]: r for r in await conn.fetch(
            "SELECT id::text AS id, title, kind FROM nodes WHERE id = ANY($1::uuid[])",
            list(ids))}
    for p in props:
        p["targets"] = []
        for ref in map(str, p["target_refs"]):
            r = rows.get(ref)
            title = r["title"] if r else _("(unknown)")
            if r and is_secret_kind(r["kind"]):
                title = _(_HIDDEN)
            p["targets"].append({"id": ref, "title": title})


async def decisions(conn: asyncpg.Connection, pending: list[dict]) -> dict[str, Any]:
    """Block "Decisions · n" (admin only): counts per type and the top 3 from
    ``pending`` (``list_proposals(status='pending')``, capped)."""
    counts = {r["action_type"]: r["n"] for r in await conn.fetch(
        "SELECT action_type, count(*) AS n FROM proposals "
        "WHERE status = 'pending' GROUP BY action_type")}
    top = sorted(pending, key=lambda p: (_type_rank(p["action_type"]),
                                         -float(p.get("confidence") or 0.0)))[:_TOP]
    await _attach_visible_targets(conn, top)
    rows = [{"short": proposal_short(p),
             "conf_class": f"conf-{5 * round(conf_pct(p) / 5)}"} for p in top]
    return {"counts": counts, "total": sum(counts.values()), "top": rows}
