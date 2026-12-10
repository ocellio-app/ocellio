"""Single source of truth for kind → colour/initial, shared by the graph legend
(graph_page), the D3 graph and the ego graph, the dashboard cluster dots, and
the entities kind chips/badges.

The scripts do not carry a copy (a46, audit F064): graph.html renders
graph_palette() into data-kind-palette for graph-core.js, _ego.html renders
ego_initials() into data-ego-kinds for ego.js (strict CSP: data attributes, no
inline script). Only the CSS mirrors (.kdot/.kbadge/.ego-node/.kb/.kf-*) remain —
CSS cannot import this module. The model is soft-typed: any *observed* kind not
in this map still renders, with a deterministic fallback colour and its first
letter, so emergent kinds are never dropped — only un-themed.
"""
from __future__ import annotations

import re

# kind → (initial, hex). Order is the legend order.
# commit (task 8, GitHub App): initial "H" (hash/SHA) — "C" belongs to concept,
# "#" belongs to tag; the colour is a free, muted green near project, because
# commits always belong to a project. Mirrors: app.css (.kdot/.kbadge),
# components.css (.ego-node) and explorer.css (.kb, a43); the graph scripts
# read graph_palette(). Sync tests in test_kind_palette*.py.
_KINDS: list[tuple[str, str, str]] = [
    ("concept", "C", "#4a7a9b"), ("fact", "F", "#7a4a9b"),
    ("decision", "D", "#9b7a4a"), ("template", "T", "#4a9b7a"),
    ("secret", "S", "#9b4a4a"), ("config", "G", "#6b7a9b"),
    ("project", "P", "#4a7a4a"), ("task", "K", "#9b9b4a"),
    ("document", "M", "#5a6a8a"), ("note", "N", "#8a8a5a"),
    ("inbox_item", "I", "#7a8a9a"), ("user", "U", "#9a7a7a"),
    ("tag", "#", "#7a9a8a"), ("skill", "L", "#c97a3a"),
    ("commit", "H", "#6a8a6a"),
]

KIND_COLORS: dict[str, str] = {k: c for k, _i, c in _KINDS}
KIND_INITIALS: dict[str, str] = {k: i for k, i, _c in _KINDS}

# Kinds the graph legend leaves un-themed. commit (Task 8) reached the D3 node
# palette and the CSS mirrors, but never the legend (the former
# pages._GRAPH_KINDS); a44 themed it in the ego graph, PR-6 (a47) closed the
# legend gap: commit gets its legend filter row. Reversible: a kind listed
# here drops out of the legend again (the ego graph themes every kind).
_LEGEND_DEFERRED: frozenset[str] = frozenset()

# Server-side legend (graph_page passes this verbatim). Kept here so the graph,
# dashboard and entities views all read the same palette.
GRAPH_KINDS: list[tuple[str, str, str]] = [
    k for k in _KINDS if k[0] not in _LEGEND_DEFERRED]


def graph_palette() -> dict[str, list[str]]:
    """kind → [initial, hex] for the D3 graph (graph-core.js), every kind."""
    return {k: [i, c] for k, i, c in _KINDS}


def ego_initials() -> dict[str, str]:
    """kind → initial for ego.js: the kinds it themes (.ego-node.k-<kind>) —
    every palette kind, commit included (a44); any other kind gets k-none
    and its first letter there."""
    return dict(KIND_INITIALS)

# Deterministic fallback palette for emergent kinds (not in _KINDS). Stable hash
# of the kind name → one of these muted hues, so the same kind always gets the
# same colour without hard-coding an enumeration.
_FALLBACK_HUES = ["#6b7a9b", "#7a8a5a", "#8a6a7a", "#5a8a8a", "#9a8a5a",
                  "#7a6a9a", "#5a7a6a", "#9a6a6a"]


def kind_color(kind: str | None) -> str:
    if kind in KIND_COLORS:
        return KIND_COLORS[kind]
    if not kind:
        return _FALLBACK_HUES[0]
    return _FALLBACK_HUES[sum(ord(ch) for ch in kind) % len(_FALLBACK_HUES)]


def kind_initial(kind: str | None) -> str:
    if kind in KIND_INITIALS:
        return KIND_INITIALS[kind]
    return (kind or "?")[:1].upper()


def kind_slug(kind: str | None) -> str:
    """kindBadge class suffix (v1 kindBadge): keep [a-z_-], fallback 'concept'.
    Feeds the k-<slug> colour classes of kind dots and badges."""
    return re.sub(r"[^a-z_-]", "", kind or "") or "concept"


# Deterministic accent colour for a context/cluster row (left border + drawer),
# derived from the slug so the same context always reads the same — no stored
# colour, no hard-coded context list.
_ACCENT_HUES = ["#7a3df0", "#168a7f", "#c08a3a", "#3f78a0", "#7a4a9b",
                "#4a7a4a", "#9b4a6a", "#5a6a8a"]


ACCENT_COUNT = len(_ACCENT_HUES)


def context_accent_idx(slug: str | None) -> int:
    """Deterministic 0..7 accent index for a context slug, so emergent contexts
    still get a stable colour (hex via context_accent)."""
    if not slug:
        return 0
    return sum(ord(ch) for ch in slug) % ACCENT_COUNT


def context_accent(slug: str | None) -> str:
    return _ACCENT_HUES[context_accent_idx(slug)]


def context_slug(ctx: str | None) -> str:
    """Badge/CSS-class slug for a context (matches the v1 contextBadge suffix):
    keep [a-z-], fallback 'privat'."""
    return re.sub(r"[^a-z-]", "", ctx or "") or "privat"
