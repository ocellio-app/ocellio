"""Code-defined per-kind write contracts (ocellio has no declared schema registry).

Seeded minimally with the kinds the webhook slice cares about. The shared gate
(validation.py) enforces these for kinds that HAVE a contract and is a no-op for
kinds that don't. Extending coverage later is a one-line entry here.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class KindContract:
    required_props: tuple[str, ...] = ()
    enum_props: dict[str, tuple[str, ...]] = field(default_factory=dict)
    required_edge_relations: tuple[str, ...] = ()


# document_type values observed in real document entities + the plexus enum.
# Conservative: enum-checked only when present, never required (MCP backlog).
_DOCUMENT_TYPES = (
    "runbook", "prd", "post-mortem", "pre-mortem", "adr-notes",
    "meeting-protocol", "design", "spec", "usability_report",
    "test_report", "post-mortem-notes", "lessons-learned",
)

KIND_CONTRACTS: dict[str, KindContract] = {
    "commit": KindContract(
        required_props=("sha",),
        required_edge_relations=("implements",),
    ),
    "document": KindContract(
        enum_props={"document_type": _DOCUMENT_TYPES},
    ),
    # pm-agent v1.0.0 status vocabulary (ocellio skill 06a6dc1b), codified per
    # S5-F spec. Enum-checked only when present: the legacy vocabulary (high/medium/…)
    # produces MCP hints, no rejection. Coupling: if the skill changes the
    # vocabulary, this entry follows (spec §9).
    "task": KindContract(
        enum_props={
            "status": ("open", "in_progress", "done", "closed", "blocked"),
            "priority": ("P1", "P2", "P3"),
        },
    ),
}
