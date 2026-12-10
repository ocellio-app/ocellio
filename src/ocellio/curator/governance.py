"""Curator governance — route a proposal to `pending` (human/agent review) or
`auto_apply`.

Conservative default (ADR entities:d19rds0zru6k30sq82o8): no action_type has a
threshold → everything is staged for review. Auto-apply is opt-in per action_type
and can be loosened later once trust is established; revert is always the net.
"""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class GovernanceConfig:
    # action_type -> minimum confidence to auto-apply. Absent => always stage.
    # NEVER configure 'alias' or 'promote' here: those are admin-confirmed only,
    # and apply_proposal refuses status='auto_applied' for them (InvalidOperation)
    # — a threshold would only make every scan pass fail loudly.
    auto_apply_thresholds: dict[str, float] = field(default_factory=dict)


# Default: nothing auto-applies.
DEFAULT_GOVERNANCE = GovernanceConfig()


def route(action_type: str, confidence: float,
          config: GovernanceConfig = DEFAULT_GOVERNANCE) -> str:
    """Return 'auto_apply' iff a threshold is set for this action_type AND the
    proposal's confidence meets it; otherwise 'pending'."""
    threshold = config.auto_apply_thresholds.get(action_type)
    if threshold is not None and confidence >= threshold:
        return "auto_apply"
    return "pending"


def from_settings(s) -> GovernanceConfig:
    """Derive runtime governance from settings (ADR 2026-08-01, Entscheidung 1).

    Only `link` is ever configured: when `curator_auto_apply_links` is on, link
    proposals with confidence >= `curator_link_auto_threshold` auto-apply (the edge
    is created immediately, reversible via event-sourced revert). Everything else —
    merges (structural) and admin-gated schema actions (alias/promote) — stays
    human-decided, so their thresholds are deliberately never set here. Flag off →
    empty thresholds == DEFAULT_GOVERNANCE (stage everything, legacy behaviour)."""
    return GovernanceConfig(
        auto_apply_thresholds={"link": s.curator_link_auto_threshold}
        if s.curator_auto_apply_links else {})
