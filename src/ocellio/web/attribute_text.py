"""Deterministic label/value rows (UI language) for a node's `properties` (S5-C Task 5).

Pure formatting only: turns the free-form `properties` JSON object into a list of
display rows so the entity page can render structured `dt`/`dd` pairs instead of
a raw JSON `<pre>` dump. Known keys get a German label; unknown keys fall back to
a raw row (key shown verbatim, monospace in the template). No DB access, no
imports from the rest of the web layer — the dict shape alone drives the output,
mirroring web/proposal_text.py.
"""
from __future__ import annotations

import json

from ocellio.web.i18n import N_, gettext

_DASH = "—"

# Known property keys → label (English key, translated on use, task 06b09311).
# Extensible: a new entry here lifts a raw key to a labelled row.
# Unknown keys stay raw.
LABELS: dict[str, str] = {
    "status": N_("Status"),
    "priority": N_("Priority"),
    "bucket": N_("Phase"),
    "owner": N_("Owner"),
    "version": N_("Version"),
    "adr_date": N_("Decision date"),
    "deadline": N_("Deadline"),
    "url": N_("Address"),
    "document_type": N_("Document type"),
    "github_repo": N_("GitHub repo"),
    # extensible — common extra keys from the ingest/curator paths:
    "name": N_("Name"),
    "confidence": N_("Confidence"),
    "severity": N_("Severity"),
    "scope": N_("Scope"),
    "signal_type": N_("Signal type"),
    "session_type": N_("Session type"),
    "session_date": N_("Session date"),
    "session_id": N_("Session ID"),
    "git_branch": N_("Git branch"),
    "is_milestone": N_("Milestone"),
    "trigger_phrases": N_("Trigger phrases"),
    "deprecated": N_("Deprecated"),
    # pm-agent vocabulary (S5-F): review cycle readable instead of raw monospace.
    "effort": N_("Effort"),
    "category": N_("Category"),
    "reopen_count": N_("Reopens"),
    "outcome": N_("Outcome"),
    "closed_at": N_("Closed on"),
    "closed_by": N_("Closed by"),
    "review_note": N_("Review note"),
    "source": N_("Source"),
    "stakeholders": N_("Stakeholders"),
}


def _coerce(properties) -> dict:
    """Normalise the asyncpg-shaped value (str OR dict) to a dict.

    asyncpg without a jsonb codec hands back the column as a JSON string on some
    paths and as a decoded dict on others (same _props muster as project_data).
    Anything that is not an object maps to an empty dict."""
    if isinstance(properties, dict):
        return properties
    if isinstance(properties, str):
        try:
            data = json.loads(properties or "{}")
        except (ValueError, TypeError):
            return {}
        return data if isinstance(data, dict) else {}
    return {}


def _format(value) -> str:
    """Human-readable German-friendly rendering of one property value."""
    if value is None:
        return _DASH
    if isinstance(value, bool):
        return gettext("Yes") if value else gettext("No")
    if isinstance(value, (list, tuple)):
        return " · ".join(_format(v) for v in value) if value else _DASH
    if isinstance(value, dict):
        return " · ".join(f"{k}: {_format(v)}" for k, v in value.items()) if value else _DASH
    return str(value)


def rows(properties: dict) -> list[dict]:
    """Return `[{label, value, raw}]` rows for a properties object.

    Known keys are translated (`raw=False`); unknown keys keep the key verbatim
    as the label (`raw=True`) so the template can render them monospace. Input
    order is preserved so the output is deterministic per input."""
    out: list[dict] = []
    for key, value in _coerce(properties).items():
        label = LABELS.get(key)
        out.append({
            "label": gettext(label) if label is not None else key,
            "value": _format(value),
            "raw": label is None,
        })
    return out
