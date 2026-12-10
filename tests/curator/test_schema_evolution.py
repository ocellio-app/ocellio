import pytest

from ocellio.canon.canonical_key import canonical_key
from ocellio.canon.resolve import resolve_label
from ocellio.core.nodes import create_node
from ocellio.curator import proposals as P
from ocellio.curator.apply import apply_proposal, revert_proposal
from ocellio.curator.schema_evolution import (
    ALIAS_PROPOSAL_CONTEXT,
    run_schema_evolution_scan,
    scan_alias_candidates,
)
from ocellio.domain.errors import InvalidOperation, PermissionDenied
from ocellio.domain.events import CreateNode


async def _seed_kind(pool, kind, n=1):
    for i in range(n):
        await create_node(pool, CreateNode(title=f"{kind}-{i}", kind=kind, context="dev"), actor="t")


# --------------------------------------------------------------------------- #
# canonical_key separation — proves the scan is needed at all
# --------------------------------------------------------------------------- #
def test_canonical_key_separates_spelling_variants_but_folds_case_sep():
    assert canonical_key("privat") != canonical_key("private")     # scan needed
    assert canonical_key("ACME Labs") == canonical_key("acme-labs")  # already folded


# --------------------------------------------------------------------------- #
# scan
# --------------------------------------------------------------------------- #
async def test_scan_finds_variant_more_observed_is_canonical(pool):
    await _seed_kind(pool, "privat", 3)
    await _seed_kind(pool, "private", 1)
    cands = await scan_alias_candidates(pool, scope="kind")
    assert len(cands) == 1
    assert cands[0].surface_form == "private"   # less-used spelling maps away
    assert cands[0].canonical == "privat"       # more-observed kept
    assert cands[0].confidence > 0.58           # trgm('privat','private') ≈ 0.67


async def test_scan_never_returns_context_scope(pool):
    await create_node(pool, CreateNode(title="a", context="privat"), actor="t")
    await create_node(pool, CreateNode(title="b", context="private"), actor="t")
    assert await scan_alias_candidates(pool, scope="context") == []


async def test_scan_excludes_secret_kind(pool):
    await _seed_kind(pool, "secret", 1)
    await _seed_kind(pool, "secrets", 1)
    # low threshold so the pair is in range — the secret GUARD (not the threshold) excludes it
    assert await scan_alias_candidates(pool, scope="kind", sim_threshold=0.4) == []


# --------------------------------------------------------------------------- #
# run + apply closes the auto-map loop (Layer-1 canonical_keys redirect)
# --------------------------------------------------------------------------- #
async def test_run_scan_proposes_then_apply_auto_maps(pool):
    await _seed_kind(pool, "privat", 3)
    await _seed_kind(pool, "private", 1)
    props = await run_schema_evolution_scan(pool)
    assert len(props) == 1
    p = props[0]
    assert p["action_type"] == "alias" and p["status"] == "pending"
    assert p["context"] == ALIAS_PROPOSAL_CONTEXT
    assert p["payload"] == {"scope": "kind", "surface_form": "private", "canonical": "privat"}

    await apply_proposal(pool, p, decided_by="admin", status="approved", decider_is_admin=True)
    async with pool.acquire() as conn:
        r = await resolve_label(conn, "kind", "private", strict=False)
    assert r.canonical == "privat"                               # variant now auto-maps
    assert any(h.kind == "auto_mapped" for h in r.hints)


async def test_run_scan_is_idempotent(pool):
    await _seed_kind(pool, "privat", 3)
    await _seed_kind(pool, "private", 1)
    await run_schema_evolution_scan(pool)
    await run_schema_evolution_scan(pool)
    assert await P.count_proposals(pool, status="pending") == 1   # target_strings dedup


# --------------------------------------------------------------------------- #
# guards + revert
# --------------------------------------------------------------------------- #
async def test_apply_alias_requires_admin(pool):
    await _seed_kind(pool, "privat", 3)
    await _seed_kind(pool, "private", 1)
    p = (await run_schema_evolution_scan(pool))[0]
    with pytest.raises(PermissionDenied):                        # non-admin decider
        await apply_proposal(pool, p, decided_by="u", status="approved")
    async with pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT canonical FROM canonical_keys WHERE scope='kind' AND key=$1",
            canonical_key("private")) == "private"               # nothing written


async def test_apply_alias_refuses_auto_applied_status(pool):
    """Alias is admin-confirmed only: governance must never auto-apply it. If a
    threshold for 'alias' is ever misconfigured, the guard surfaces a clear
    InvalidOperation instead of a bare PermissionDenied from the admin gate."""
    await _seed_kind(pool, "privat", 3)
    await _seed_kind(pool, "private", 1)
    p = (await run_schema_evolution_scan(pool))[0]
    for admin in (False, True):
        with pytest.raises(InvalidOperation, match="auto-appl"):
            await apply_proposal(pool, p, decided_by="curator",
                                 status="auto_applied", decider_is_admin=admin)
    assert (await P.get_proposal(pool, p["id"]))["status"] == "pending"
    async with pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT canonical FROM canonical_keys WHERE scope='kind' AND key=$1",
            canonical_key("private")) == "private"               # nothing written


async def test_apply_context_alias_is_rejected(pool):
    p = await P.create_proposal(
        pool, action_type="alias",
        payload={"scope": "context", "surface_form": "private", "canonical": "privat"},
        confidence=0.9, proposed_by="x", target_refs=[], context=ALIAS_PROPOSAL_CONTEXT,
        target_strings=["s:context", "private", "privat"])
    with pytest.raises(InvalidOperation):                        # admin, but context is rejected
        await apply_proposal(pool, p, decided_by="admin", status="approved", decider_is_admin=True)
    assert (await P.get_proposal(pool, p["id"]))["status"] == "pending"


async def test_alias_revert_restores_mapping(pool):
    await _seed_kind(pool, "privat", 3)
    await _seed_kind(pool, "private", 1)
    p = (await run_schema_evolution_scan(pool))[0]
    applied = await apply_proposal(pool, p, decided_by="admin", status="approved", decider_is_admin=True)
    reverted = await revert_proposal(pool, applied, actor="admin", decider_is_admin=True)
    assert reverted["status"] == "reverted"
    async with pool.acquire() as conn:
        r = await resolve_label(conn, "kind", "private", strict=False)
    assert r.canonical == "private"                              # mapping undone


async def test_alias_revert_divergence_guard(pool):
    await _seed_kind(pool, "privat", 3)
    await _seed_kind(pool, "private", 1)
    p = (await run_schema_evolution_scan(pool))[0]
    applied = await apply_proposal(pool, p, decided_by="admin", status="approved", decider_is_admin=True)
    # something else changes the mapping out from under us → revert must refuse
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE canonical_keys SET canonical='other' WHERE scope='kind' AND key=$1",
            canonical_key("private"))
    with pytest.raises(InvalidOperation):
        await revert_proposal(pool, applied, actor="admin", decider_is_admin=True)


async def test_forward_only_existing_nodes_keep_kind(pool):
    old = await create_node(pool, CreateNode(title="legacy", kind="private", context="dev"), actor="t")
    await _seed_kind(pool, "privat", 3)
    p = (await run_schema_evolution_scan(pool))[0]
    await apply_proposal(pool, p, decided_by="admin", status="approved", decider_is_admin=True)
    async with pool.acquire() as conn:
        # existing node keeps its stored kind (forward-only; not migrated)
        assert (await conn.fetchval("SELECT kind FROM nodes WHERE id=$1", old["id"])) == "private"
    # but a NEW write of the variant now auto-maps to the canonical
    fresh = await create_node(pool, CreateNode(title="fresh", kind="private", context="dev"), actor="t")
    assert fresh["kind"] == "privat"


async def test_false_friend_plural_excluded_but_real_variant_surfaces(pool):
    await _seed_kind(pool, "note", 1)
    await _seed_kind(pool, "notes", 1)        # plural, trgm ≈ 0.57 < 0.58 → excluded
    await _seed_kind(pool, "organisation", 1)
    await _seed_kind(pool, "organization", 1)  # real variant, trgm ≈ 0.63 → surfaced
    cands = await scan_alias_candidates(pool, scope="kind")
    pairs = {frozenset((c.surface_form, c.canonical)) for c in cands}
    assert frozenset(("note", "notes")) not in pairs
    assert frozenset(("organisation", "organization")) in pairs


async def test_rejected_pair_is_not_reproposed(pool):
    await _seed_kind(pool, "privat", 3)
    await _seed_kind(pool, "private", 1)
    p = (await run_schema_evolution_scan(pool))[0]
    from ocellio.curator.apply import reject_proposal
    await reject_proposal(pool, p["id"], "admin")
    again = await run_schema_evolution_scan(pool)               # must not re-surface
    assert again == []
    assert await P.count_proposals(pool, status="pending") == 0


async def test_scan_label_scope_direction_uses_relation_count(pool):
    from ocellio.core.edges import create_edge
    from ocellio.domain.events import CreateEdge
    a = await create_node(pool, CreateNode(title="a", context="dev"), actor="t")
    b = await create_node(pool, CreateNode(title="b", context="dev"), actor="t")
    for _ in range(3):
        await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=b["id"],
                                           label="organisation", context="dev"), actor="t")
    await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=b["id"],
                                       label="organization", context="dev"), actor="t")
    cands = await scan_alias_candidates(pool, scope="label")
    assert len(cands) == 1
    # 'organisation' observed 3× (schema_registry scope='relation') → kept as canonical
    assert cands[0].canonical == "organisation"
    assert cands[0].surface_form == "organization"


# --------------------------------------------------------------------------- #
# ADR-AZ 06aca125 §5.2 — the skill kind is never aliased, in either direction
# --------------------------------------------------------------------------- #
async def test_scan_excludes_skill_kind(pool):
    await _seed_kind(pool, "skill", 3)
    await _seed_kind(pool, "skil", 1)
    assert await scan_alias_candidates(pool, scope="kind", sim_threshold=0.4) == []


async def test_apply_skill_alias_is_rejected_for_an_admin(pool):
    for surface, canonical in (("skil", "skill"), ("skill", "skil")):
        p = await P.create_proposal(
            pool, action_type="alias",
            payload={"scope": "kind", "surface_form": surface, "canonical": canonical},
            confidence=0.9, proposed_by="x", target_refs=[],
            context=ALIAS_PROPOSAL_CONTEXT, target_strings=["s:kind", surface, canonical])
        with pytest.raises(InvalidOperation) as exc:
            await apply_proposal(pool, p, decided_by="admin", status="approved",
                                 decider_is_admin=True)
        assert str(exc.value) == "skill kind is not aliasable"
        assert (await P.get_proposal(pool, p["id"]))["status"] == "pending"
