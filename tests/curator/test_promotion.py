"""S3 promotion mechanic: schema_registry 'emerging' -> 'established' proposals.

Scan side: threshold boundary, scope coverage, secret exclusion, dedupe, and the
never-re-litigate policy (a decided promote proposal pins the (scope, name) key).
Apply/revert side: admin-only, single-txn status flip with the revert pre-state
stashed in the payload (the registry is not event-sourced), divergence guards.
Worker side: the settings flag gates the periodic loop (ON by default)."""
from types import SimpleNamespace

import pytest

from ocellio.canon.registry import observe
from ocellio.curator import proposals as P
from ocellio.curator import worker as W
from ocellio.curator.apply import apply_proposal, reject_proposal, revert_proposal
from ocellio.curator.governance import GovernanceConfig
from ocellio.curator.promotion import (
    PROMOTION_MIN_COUNT,
    PROMOTION_PROPOSAL_CONTEXT,
    run_promotion_once,
    scan_promotion_candidates,
)
from ocellio.domain.errors import InvalidOperation, PermissionDenied


async def _observe(pool, scope, name, n):
    async with pool.acquire() as conn:
        for _ in range(n):
            await observe(conn, scope, name)


async def _registry_status(pool, scope, name):
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT status FROM schema_registry WHERE scope=$1 AND name=$2", scope, name)


async def _one_proposal(pool, *, min_count=3):
    await _observe(pool, "kind", "idea", min_count)
    props = await run_promotion_once(pool, min_count=min_count)
    assert len(props) == 1
    return props[0]


# --------------------------------------------------------------------------- #
# scan
# --------------------------------------------------------------------------- #
async def test_scan_threshold_boundary(pool):
    await _observe(pool, "kind", "idea", 3)      # == min_count → candidate
    await _observe(pool, "kind", "draft", 2)     # min_count - 1 → not yet
    cands = await scan_promotion_candidates(pool, min_count=3)
    assert [(c["scope"], c["name"], c["observed_count"]) for c in cands] == \
        [("kind", "idea", 3)]


async def test_scan_covers_kind_and_relation_but_not_context(pool):
    await _observe(pool, "kind", "idea", 3)
    await _observe(pool, "relation", "depends_on", 3)
    await _observe(pool, "context", "dev", 5)    # scoping boundary, not vocabulary
    cands = await scan_promotion_candidates(pool, min_count=3)
    assert {(c["scope"], c["name"]) for c in cands} == \
        {("kind", "idea"), ("relation", "depends_on")}


async def test_scan_excludes_secret_kind(pool):
    await _observe(pool, "kind", "secret", 5)
    await _observe(pool, "kind", "Secret", 5)    # canonical-key variant, same guard
    assert await scan_promotion_candidates(pool, min_count=3) == []


async def test_scan_skips_already_established(pool):
    await _observe(pool, "kind", "idea", 5)
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE schema_registry SET status='established' WHERE scope='kind' AND name='idea'")
    assert await scan_promotion_candidates(pool, min_count=3) == []


# --------------------------------------------------------------------------- #
# run_promotion_once — proposal shape, confidence, dedupe, never re-litigate
# --------------------------------------------------------------------------- #
async def test_run_once_proposes_with_payload_and_confidence(pool):
    p = await _one_proposal(pool, min_count=3)
    assert p["action_type"] == "promote" and p["status"] == "pending"
    assert p["context"] == PROMOTION_PROPOSAL_CONTEXT == "_schema"
    assert p["target_refs"] == []
    # set key carries the alias-style scope tag (collision-free across scopes)
    assert sorted(p["target_strings"]) == ["idea", "s:kind"]
    assert p["payload"] == {"scope": "kind", "name": "idea", "from_status": "emerging",
                            "to_status": "established", "observed_count": 3}
    assert p["confidence"] == 0.5                # 3 / (2*3), 0.5 at the bar
    assert p["proposed_by"] == "promotion"
    assert "idea" in p["rationale"] and "established" in p["rationale"]


async def test_confidence_caps_at_one(pool):
    await _observe(pool, "kind", "idea", 8)      # 8 / (2*3) = 1.33 → capped
    p = (await run_promotion_once(pool, min_count=3))[0]
    assert p["confidence"] == 1.0


async def test_run_once_is_idempotent(pool):
    await _observe(pool, "kind", "idea", 3)
    await run_promotion_once(pool, min_count=3)
    again = await run_promotion_once(pool, min_count=3)   # pending excluded in SQL
    assert again == []
    assert await P.count_proposals(pool, status="pending") == 1


async def test_rejected_key_is_not_reproposed(pool):
    p = await _one_proposal(pool, min_count=3)
    await reject_proposal(pool, p["id"], "admin")
    assert await run_promotion_once(pool, min_count=3) == []
    assert await P.count_proposals(pool, status="pending") == 0


async def test_reverted_key_is_not_reproposed(pool):
    """After a revert the row is 'emerging' again, but the admin already ruled —
    the decided proposal pins the key (never re-litigate)."""
    p = await _one_proposal(pool, min_count=3)
    applied = await apply_proposal(pool, p, decided_by="admin", status="approved",
                                   decider_is_admin=True)
    await revert_proposal(pool, applied, actor="admin", decider_is_admin=True)
    assert await _registry_status(pool, "kind", "idea") == "emerging"
    assert await run_promotion_once(pool, min_count=3) == []


# --------------------------------------------------------------------------- #
# apply
# --------------------------------------------------------------------------- #
async def test_apply_flips_status_and_stamps_prev(pool):
    p = await _one_proposal(pool, min_count=3)
    out = await apply_proposal(pool, p, decided_by="admin", status="approved",
                               decider_is_admin=True)
    assert out["status"] == "approved"
    assert out["payload"]["prev_status"] == "emerging"
    assert await _registry_status(pool, "kind", "idea") == "established"


async def test_apply_requires_admin(pool):
    p = await _one_proposal(pool, min_count=3)
    with pytest.raises(PermissionDenied):
        await apply_proposal(pool, p, decided_by="u", status="approved")
    assert await _registry_status(pool, "kind", "idea") == "emerging"   # untouched
    assert (await P.get_proposal(pool, p["id"]))["status"] == "pending"


async def test_apply_refuses_when_status_changed(pool):
    p = await _one_proposal(pool, min_count=3)
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE schema_registry SET status='deprecated' WHERE scope='kind' AND name='idea'")
    with pytest.raises(InvalidOperation):
        await apply_proposal(pool, p, decided_by="admin", status="approved",
                             decider_is_admin=True)
    assert (await P.get_proposal(pool, p["id"]))["status"] == "pending"
    assert await _registry_status(pool, "kind", "idea") == "deprecated"  # untouched


async def test_apply_refuses_auto_applied_status(pool):
    """Promotion is admin-confirmed only: governance must never auto-apply it.
    The guard fires regardless of decider_is_admin (auto_applied means no human
    decided) and leaves the proposal and registry untouched."""
    p = await _one_proposal(pool, min_count=3)
    for admin in (False, True):
        with pytest.raises(InvalidOperation, match="auto-appl"):
            await apply_proposal(pool, p, decided_by="curator",
                                 status="auto_applied", decider_is_admin=admin)
    assert (await P.get_proposal(pool, p["id"]))["status"] == "pending"
    assert await _registry_status(pool, "kind", "idea") == "emerging"


async def test_run_once_with_promote_auto_apply_config_surfaces_clear_error(pool):
    """A GovernanceConfig that routes 'promote' to auto_apply is a misconfiguration.
    The pass must fail with a clear InvalidOperation (not a bare PermissionDenied
    from the admin gate), never flip the registry, and leave the staged proposal
    pending — reviewable, not silently dropped."""
    await _observe(pool, "kind", "idea", 3)
    cfg = GovernanceConfig(auto_apply_thresholds={"promote": 0.0})
    with pytest.raises(InvalidOperation, match="auto-appl"):
        await run_promotion_once(pool, min_count=3, config=cfg)
    assert await _registry_status(pool, "kind", "idea") == "emerging"
    assert await P.count_proposals(pool, status="pending") == 1


# --------------------------------------------------------------------------- #
# revert
# --------------------------------------------------------------------------- #
async def test_revert_restores_emerging(pool):
    p = await _one_proposal(pool, min_count=3)
    applied = await apply_proposal(pool, p, decided_by="admin", status="approved",
                                   decider_is_admin=True)
    reverted = await revert_proposal(pool, applied, actor="admin", decider_is_admin=True)
    assert reverted["status"] == "reverted"
    assert await _registry_status(pool, "kind", "idea") == "emerging"


async def test_revert_requires_admin(pool):
    p = await _one_proposal(pool, min_count=3)
    applied = await apply_proposal(pool, p, decided_by="admin", status="approved",
                                   decider_is_admin=True)
    with pytest.raises(PermissionDenied):
        await revert_proposal(pool, applied, actor="u", decider_is_admin=False)
    assert await _registry_status(pool, "kind", "idea") == "established"  # still applied


async def test_revert_latest_only_guard(pool):
    p = await _one_proposal(pool, min_count=3)
    applied = await apply_proposal(pool, p, decided_by="admin", status="approved",
                                   decider_is_admin=True)
    async with pool.acquire() as conn:   # status changed out from under us
        await conn.execute(
            "UPDATE schema_registry SET status='deprecated' WHERE scope='kind' AND name='idea'")
    with pytest.raises(InvalidOperation):
        await revert_proposal(pool, applied, actor="admin", decider_is_admin=True)
    assert (await P.get_proposal(pool, p["id"]))["status"] == "approved"  # still applied


# --------------------------------------------------------------------------- #
# worker gating + settings defaults
# --------------------------------------------------------------------------- #
def _coro_names(tasks):
    names = [t.cr_code.co_name for t in tasks]
    for t in tasks:
        t.close()
    return names


def test_worker_periodic_tasks_promotion_on_by_default():
    names = _coro_names(W._periodic_tasks(None, SimpleNamespace()))
    assert "run_promotion_forever" in names
    # the other global scans stay opt-in OFF
    assert "run_schema_forever" not in names
    assert "run_retrieval_feedback_forever" not in names


def test_worker_periodic_tasks_promotion_flag_disables():
    names = _coro_names(
        W._periodic_tasks(None, SimpleNamespace(curator_promotion_enabled=False)))
    assert "run_promotion_forever" not in names


def test_worker_periodic_tasks_thread_config():
    """Plan T1: every governance-aware periodic loop receives the from_settings
    config, not DEFAULT_GOVERNANCE. Inspect each not-yet-started coroutine's frame
    locals for the exact config passed (run_expiry_forever takes no config)."""
    cfg = GovernanceConfig(auto_apply_thresholds={"link": 0.8})
    settings = SimpleNamespace(curator_schema_evolution_enabled=True,
                               curator_retrieval_feedback_enabled=True,
                               curator_promotion_enabled=True)
    tasks = W._periodic_tasks(None, settings, config=cfg)
    try:
        carried = {t.cr_code.co_name: t.cr_frame.f_locals.get("config") for t in tasks}
    finally:
        for t in tasks:
            t.close()
    for name in ("run_schema_forever", "run_retrieval_feedback_forever",
                 "run_promotion_forever"):
        assert carried[name] is cfg
    assert carried["run_expiry_forever"] is None   # no governance in the TTL loop


def test_settings_defaults():
    from ocellio.settings import Settings
    s = Settings()
    assert s.curator_promotion_enabled is True
    assert s.curator_promotion_interval == 3600.0
    assert s.curator_promotion_min_count == 10
    assert PROMOTION_MIN_COUNT == 10
