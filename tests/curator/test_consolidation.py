from ocellio.core.nodes import create_node
from ocellio.curator import proposals as P
from ocellio.curator.consolidation import (
    run_consolidation,
    run_consolidation_for_node,
    scan_candidates_for_node,
    scan_consolidation_candidates,
)
from ocellio.domain.events import CreateNode


async def _n(pool, title, context="dev"):
    return await create_node(pool, CreateNode(title=title, context=context), actor="t")


async def _pending_link(pool, a, b, context="dev"):
    return await P.create_proposal(
        pool, action_type="link",
        payload={"src_id": str(a["id"]), "dst_id": str(b["id"]), "label": "mentions"},
        confidence=0.0, proposed_by="auto-linking",
        target_refs=[a["id"], b["id"]], context=context)


async def _embed(pool, node_id, value=1.0):
    """Insert an embeddings row with a constant 1024-vector (identical values ⇒
    cosine similarity 1.0 between two such nodes)."""
    vec = "[" + ",".join([str(value)] * 1024) + "]"
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO embeddings (node_id, model, vector, content_hash) "
            "VALUES ($1, 'test', $2::vector, 'h')", node_id, vec)


# --------------------------------------------------------------------------- #
# scanning
# --------------------------------------------------------------------------- #
async def test_scan_finds_title_near_duplicate(pool):
    a = await _n(pool, "Quarterly Revenue Report 2026")
    b = await _n(pool, "Quarterly Revenue Report 2026 ")  # near-identical title
    cands = await scan_consolidation_candidates(pool, context="dev", title_threshold=0.5)
    assert len(cands) == 1
    c = cands[0]
    assert {c.into_id, c.from_id} == {a["id"], b["id"]}
    assert c.into_id == a["id"]            # older (uuid7) is the merge target
    assert c.confidence > 0.5 and c.via == "title"


async def test_scan_ignores_distinct_nodes(pool):
    await _n(pool, "Postgres connection pooling")
    await _n(pool, "Banana bread recipe")
    cands = await scan_consolidation_candidates(pool, context="dev", title_threshold=0.5)
    assert cands == []


async def test_scan_finds_embedding_pair(pool):
    a = await _n(pool, "Alpha")
    b = await _n(pool, "Totally different wording")
    await _embed(pool, a["id"])
    await _embed(pool, b["id"])  # identical vectors ⇒ cosine sim 1.0
    cands = await scan_consolidation_candidates(pool, context="dev",
                                                sim_threshold=0.9, title_threshold=0.99)
    assert len(cands) == 1
    assert cands[0].via == "embedding" and cands[0].confidence > 0.9


async def test_scan_is_context_scoped(pool):
    await _n(pool, "Shared Title", context="dev")
    await _n(pool, "Shared Title", context="other")  # different context → no pair
    cands = await scan_consolidation_candidates(pool, context="dev", title_threshold=0.5)
    assert cands == []


# --------------------------------------------------------------------------- #
# run → proposals
# --------------------------------------------------------------------------- #
async def test_run_creates_one_pending_merge_proposal(pool):
    await _n(pool, "Onboarding Checklist")
    await _n(pool, "Onboarding Checklist!")
    props = await run_consolidation(pool, context="dev", title_threshold=0.5)
    assert len(props) == 1
    assert props[0]["action_type"] == "merge" and props[0]["status"] == "pending"
    assert props[0]["proposed_by"] == "consolidation"
    assert await P.count_proposals(pool, status="pending") == 1


async def test_run_is_idempotent(pool):
    await _n(pool, "Onboarding Checklist")
    await _n(pool, "Onboarding Checklist!")
    await run_consolidation(pool, context="dev", title_threshold=0.5)
    await run_consolidation(pool, context="dev", title_threshold=0.5)  # re-run dedupes
    assert await P.count_proposals(pool, status="pending") == 1


# --------------------------------------------------------------------------- #
# disjointness: never propose a MERGE for a pair that already has a pending LINK
# (symmetric to the link mechanics' merge-band exclusion; review S3-D finding #4)
# --------------------------------------------------------------------------- #
async def test_pending_link_blocks_whole_context_merge(pool):
    a = await _n(pool, "Onboarding Checklist")
    b = await _n(pool, "Onboarding Checklist!")
    await _pending_link(pool, a, b)
    props = await run_consolidation(pool, context="dev", title_threshold=0.5)
    assert props == []                                   # merge suppressed by pending link
    assert await P.count_proposals(pool, status="pending") == 1   # only the link remains


async def test_pending_link_blocks_node_merge(pool):
    a = await _n(pool, "Release Notes v2")
    b = await _n(pool, "Release Notes v2!")
    await _pending_link(pool, a, b)
    props = await run_consolidation_for_node(pool, node_id=b["id"], context="dev",
                                             title_threshold=0.5)
    assert props == []
    assert await P.count_proposals(pool, status="pending") == 1


async def test_pending_link_in_other_context_does_not_block_merge(pool):
    """The link guard is context-scoped: a pending link in a DIFFERENT context must not
    suppress a merge here."""
    a = await _n(pool, "Onboarding Checklist")
    b = await _n(pool, "Onboarding Checklist!")
    await _pending_link(pool, a, b, context="other")    # link lives in another context
    props = await run_consolidation(pool, context="dev", title_threshold=0.5)
    assert len(props) == 1 and props[0]["action_type"] == "merge"


# --------------------------------------------------------------------------- #
# secret exclusion — secret titles must never reach a proposal
# --------------------------------------------------------------------------- #
async def _secret(pool, title):
    return await create_node(pool, CreateNode(title=title, kind="secret", context="dev"), actor="t")


async def test_scan_excludes_two_secret_nodes(pool):
    await _secret(pool, "Prod API Key")
    await _secret(pool, "Prod API Key ")  # near-identical secret title
    cands = await scan_consolidation_candidates(pool, context="dev", title_threshold=0.5)
    assert cands == []  # no secret pair is ever proposed


async def test_scan_excludes_secret_paired_with_normal(pool):
    await _secret(pool, "Shared Sensitive Name")
    await _n(pool, "Shared Sensitive Name")  # note-kind with same title
    cands = await scan_consolidation_candidates(pool, context="dev", title_threshold=0.5)
    assert cands == []  # a secret on either side excludes the pair


# --------------------------------------------------------------------------- #
# ADR-AZ 06aca125 §5.2 — no proposal the merge structure lock would refuse
# --------------------------------------------------------------------------- #
async def _typed(pool, title, kind, properties=None):
    return await create_node(pool, CreateNode(title=title, kind=kind, context="dev",
                                              properties=properties or {}), actor="t")


async def test_scan_skips_bound_and_mixed_skill_pairs(pool):
    await _typed(pool, "Deploy Runbook Alpha", "skill", {"name": "a"})
    await _typed(pool, "Deploy Runbook Alpha ", "note")
    await _typed(pool, "Agent Project Beta", "project", {"agent_user_id": "bot"})
    await _typed(pool, "Agent Project Beta ", "project")
    await _typed(pool, "Null Binding Gamma", "project", {"agent_user_id": None})
    await _typed(pool, "Null Binding Gamma ", "project")
    s1 = await _typed(pool, "Skill Pair Delta", "skill", {"name": "d"})
    s2 = await _typed(pool, "Skill Pair Delta ", "skill", {"name": "d"})
    cands = await scan_consolidation_candidates(pool, context="dev", title_threshold=0.5)
    assert [{c.into_id, c.from_id} for c in cands] == [{s1["id"], s2["id"]}]


async def test_node_scan_skips_bound_and_mixed_skill_pairs(pool):
    bound = await _typed(pool, "Agent Project Beta", "project", {"agent_user_id": None})
    peer = await _typed(pool, "Agent Project Beta ", "project")
    skill = await _typed(pool, "Deploy Runbook Alpha", "skill", {"name": "a"})
    await _typed(pool, "Deploy Runbook Alpha ", "note")
    for node in (bound, peer, skill):
        assert await scan_candidates_for_node(pool, node_id=node["id"],
                                              title_threshold=0.5) == []
