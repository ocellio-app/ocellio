"""Canonical relation names (FR-5, task 06b088cb-dd81).

owner 2026-11-28: "as proposed" — synonyms are written under one name, and
the two inverse names are written as their forward relation with the
direction reversed:

  related_to, related    → relates_to
  references             → mentions
  based_on, informed_by  → derived_from
  produced_by            → produces   (src and dst swapped)
  documented_by          → documents  (src and dst swapped)

core.edges applies this on every write; has_relation filters accept the old
names too. Existing edges are reported and rewritten only on the owner's go
(ocellio.ops.relation_aliases).
"""
from __future__ import annotations

RELATION_ALIASES = {"related_to": "relates_to", "related": "relates_to",
                    "references": "mentions",
                    "based_on": "derived_from", "informed_by": "derived_from"}
RELATION_INVERSES = {"produced_by": "produces", "documented_by": "documents"}
_FLIP = {"out": "in", "in": "out"}


def canonical_relation(label: str) -> tuple[str, bool]:
    """(canonical name, direction reversed?) for a relation label."""
    key = (label or "").strip().lower()
    if key in RELATION_INVERSES:
        return RELATION_INVERSES[key], True
    if key in RELATION_ALIASES:
        return RELATION_ALIASES[key], False
    return label, False


def canonical_filter(label: str, direction: str) -> tuple[str, str]:
    """A has_relation filter on an old name, as a filter on the canonical one."""
    name, reversed_ = canonical_relation(label)
    return name, (_FLIP.get(direction, direction) if reversed_ else direction)
