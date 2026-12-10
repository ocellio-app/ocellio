"""Orchestration: submit a proposal through governance (create + maybe auto-apply).

Mechanic workers (consolidation, …) call submit_proposal. Web/MCP review surfaces
call apply/reject directly. Kept separate from proposals.py / apply.py so the
import graph stays acyclic (service → {proposals, governance, apply}).
"""
import logging

import asyncpg

from ocellio.curator import apply as _apply
from ocellio.curator import proposals as _p
from ocellio.curator.governance import DEFAULT_GOVERNANCE, GovernanceConfig, route

_log = logging.getLogger("ocellio.curator.service")


async def submit_proposal(
    pool: asyncpg.Pool, *, action_type: str, payload: dict, confidence: float,
    proposed_by: str, target_refs: list, context: str, rationale: str | None = None,
    config: GovernanceConfig = DEFAULT_GOVERNANCE, target_strings: list | None = None,
) -> dict | None:
    """Create a proposal (deduped) and, if governance routes it to auto_apply,
    apply it immediately. Returns the (possibly applied) proposal — or None when
    insert-time disjointness refused it (an opposite-type pending proposal already
    holds the pair; see proposals.create_proposal). Mechanics skip a None."""
    prop = await _p.create_proposal(
        pool, action_type=action_type, payload=payload, confidence=confidence,
        proposed_by=proposed_by, target_refs=target_refs, context=context,
        rationale=rationale, status="pending", target_strings=target_strings)
    if prop is None:
        _log.debug("submit_proposal: %s by %s skipped — disjointness block for %s (%s)",
                   action_type, proposed_by, target_refs, context)
        return None
    decision = route(action_type, confidence, config)
    if decision == "auto_apply" and prop["status"] == "pending":
        prop = await _apply.apply_proposal(
            pool, prop, decided_by="curator", status="auto_applied")
    return prop
