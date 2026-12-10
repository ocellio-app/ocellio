"""Deterministic German plain-text explanations for curator proposals (S5-P2).

Pure formatting only: takes the proposal dict the web layer already builds
(curator.proposals row, run through web.proposals._attach_targets so it carries
"targets": [{"id", "title", "status"}, ...] in target_refs order) and turns it
into one German sentence a non-technical reviewer can read — no "sim=", no
"consolidation", no internal jargon. No DB access, no imports from
ocellio.curator: everything here is derived from the dict shape alone.
"""
from __future__ import annotations

from ocellio.web.i18n import N_
from ocellio.web.i18n import gettext as _

_UNKNOWN = N_("(unknown)")

# action_type -> (group title, line explaining the consequence). English keys,
# translated by the caller on use (task 06b09311). Caller looks up an unlisted
# action_type itself via GROUP_INFO.get(t, (t, "")).
GROUP_INFO: dict[str, tuple[str, str]] = {
    "merge": (N_("Merge"),
              N_("The newer entry goes into the older one; nothing is lost, reversible.")),
    "link": (N_("Link"),
             N_("Creates a weak “mentions” connection; reversible at any time.")),
    "promote": (N_("Establish type"),
                N_("Makes an observed type official; changes only the registry, "
                   "no entries.")),
}


def conf_pct(prop: dict) -> int:
    """Confidence as a rounded percentage (0-100)."""
    return round(float(prop.get("confidence") or 0.0) * 100)


def _title_by_id(targets: list[dict], target_id) -> str | None:
    """Title of the target whose id matches target_id, or None if absent."""
    if target_id is None:
        return None
    tid = str(target_id)
    for t in targets:
        if str(t.get("id")) == tid:
            return t.get("title") or None
    return None


def _title_at(targets: list[dict], index: int) -> str:
    if index < len(targets):
        return targets[index].get("title") or _(_UNKNOWN)
    return _(_UNKNOWN)


def _merge_titles(prop: dict) -> tuple[str, str]:
    """Resolve (from_title, into_title) for a merge proposal.

    consolidation.py always submits target_refs=[into_id, from_id]: into_id is
    the OLDER node kept as the merge target (survives), from_id the NEWER node
    merged away (src/ocellio/curator/consolidation.py:44-52 Candidate docstring
    + the `a.id < b.id` join condition in _EMBED_SQL/_TRGM_SQL, and the explicit
    into/from swap in scan_candidates_for_node). Both scan paths guarantee
    into_id < from_id, and create_proposal's ascending sort of target_refs
    (proposals.py:77) preserves that order, so prop["targets"][0] is into and
    prop["targets"][1] is from under _attach_targets's positional shape
    (web/proposals.py:64-66). payload carries the same into_id/from_id pair
    explicitly (consolidation.py:147/257) and is authoritative, so prefer
    matching targets by id there; fall back to position when payload lacks the
    keys, and to the "(unbekannt)" placeholder when a title can't be found."""
    targets = prop.get("targets") or []
    payload = prop.get("payload") or {}
    into_title = _title_by_id(targets, payload.get("into_id"))
    from_title = _title_by_id(targets, payload.get("from_id"))
    if into_title is None and from_title is None and targets:
        into_title = targets[0].get("title") if len(targets) > 0 else None
        from_title = targets[1].get("title") if len(targets) > 1 else None
    return (from_title or _(_UNKNOWN), into_title or _(_UNKNOWN))


def explain(prop: dict) -> str:
    """One sentence in the UI language explaining what a proposal would do."""
    action_type = prop.get("action_type")
    conf = conf_pct(prop)
    if action_type == "merge":
        from_title, into_title = _merge_titles(prop)
        return _("“%(a)s” seems to be the same as “%(b)s” (%(conf)s%% sure).") % {
            "a": from_title, "b": into_title, "conf": conf}
    if action_type == "link":
        targets = prop.get("targets") or []
        a, b = _title_at(targets, 0), _title_at(targets, 1)
        return _("“%(a)s” and “%(b)s” are related in content (%(conf)s%%).") % {
            "a": a, "b": b, "conf": conf}
    if action_type == "promote":
        payload = prop.get("payload") or {}
        name = payload.get("name") or _(_UNKNOWN)
        n = payload.get("observed_count")
        n_str = str(n) if n is not None else "?"
        # scope='relation' promotes an edge label, 'kind' a node kind — the group
        # title stays "Art/Beziehung etablieren" (GROUP_INFO), only the sentence noun
        # differentiates so a reviewer reads the right thing.
        if payload.get("scope") == "relation":
            return _("The relation “%(name)s” was used %(n)s× and can become official.") % {
                "name": name, "n": n_str}
        return _("The type “%(name)s” was used %(n)s× and can become official.") % {
            "name": name, "n": n_str}
    return prop.get("rationale") or ""
