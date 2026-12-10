import math

from ocellio.core.edges import create_edge
from ocellio.core.nodes import create_node
from ocellio.curator import queue as Q
from ocellio.curator import worker as W
from ocellio.curator.apply import apply_proposal, revert_proposal
from ocellio.curator.linking import run_linking_for_node, scan_link_candidates_for_node
from ocellio.curator.relation_namer import FakeRelationNamer, NamingResult
from ocellio.domain.events import CreateEdge, CreateNode


async def _n(pool, title, kind=None):
    return await create_node(pool, CreateNode(title=title, kind=kind, context="dev"), actor="t")


def _unit_vec(cos: float, dim: int = 1024) -> str:
    # Unit vector [cos, sin, 0, …]; cosine_sim against e0 ([1,0,…]) == cos, so a
    # subject embedded at cos=1.0 and a peer at cos=X are exactly X-similar.
    v = [0.0] * dim
    v[0] = cos
    v[1] = math.sqrt(max(0.0, 1.0 - cos * cos))
    return "[" + ",".join(repr(x) for x in v) + "]"


async def _embed(pool, node_id, cos: float):
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO embeddings (node_id, model, vector, content_hash, updated_at) "
            "VALUES ($1,'stub',$2::vector,'manual',now()) "
            "ON CONFLICT (node_id) DO UPDATE SET vector=$2::vector, model='stub', "
            "content_hash='manual'",
            node_id, _unit_vec(cos))


async def _pair(pool, sub_title, peer_title, peer_cos, *, peer_kind=None):
    s = await _n(pool, sub_title)
    p = await _n(pool, peer_title, kind=peer_kind)
    await _embed(pool, s["id"], 1.0)
    await _embed(pool, p["id"], peer_cos)
    return s, p


# --------------------------------------------------------------------------- #
# band scan
# --------------------------------------------------------------------------- #
async def test_scan_finds_inband_peer(pool):
    s, p = await _pair(pool, "Photosynthesis overview", "Chloroplast structure", 0.85)
    cands = await scan_link_candidates_for_node(pool, node_id=s["id"])
    assert len(cands) == 1
    assert {cands[0].src_id, cands[0].dst_id} == {str(s["id"]), str(p["id"])}
    assert 0.80 < cands[0].confidence < 0.90
    # deterministic direction: smaller uuid7 is src
    assert cands[0].src_id < cands[0].dst_id


async def test_scan_excludes_merge_band_peer(pool):
    # cos >= merge_thresh (0.92) → that's S3-A's job, not a link
    s, _ = await _pair(pool, "Quarterly report draft", "Quarterly report final", 0.95)
    assert await scan_link_candidates_for_node(pool, node_id=s["id"]) == []


async def test_scan_excludes_distant_peer(pool):
    s, _ = await _pair(pool, "Banana bread recipe", "Postgres replication", 0.50)
    assert await scan_link_candidates_for_node(pool, node_id=s["id"]) == []


async def test_scan_excludes_already_linked_pair(pool):
    s, p = await _pair(pool, "Already linked subject", "Already linked peer", 0.85)
    await create_edge(
        pool, CreateEdge(src_id=s["id"], dst_id=p["id"], label="mentions", context="dev"),
        actor="t")
    assert await scan_link_candidates_for_node(pool, node_id=s["id"]) == []


async def test_scan_excludes_title_merge_candidate(pool):
    # Near-identical titles (high trgm) are a consolidation MERGE candidate, so even
    # with embedding in the link band they must NOT be proposed as a link.
    s, p = await _pair(pool, "Database index internals", "Database index internal", 0.85)
    assert await scan_link_candidates_for_node(pool, node_id=s["id"]) == []
    # the SAME embedding-band pair IS a link candidate once the title gate is opened
    # — proves the title condition (not the band) is what excluded it.
    cands = await scan_link_candidates_for_node(
        pool, node_id=s["id"], merge_title_threshold=1.0)
    assert len(cands) == 1
    assert {cands[0].src_id, cands[0].dst_id} == {str(s["id"]), str(p["id"])}


async def test_title_boundary_handoff_is_exclusive(pool):
    # Pin the >=/< handoff at the title threshold: at trgm == threshold consolidation
    # MERGES (>=) and linking EXCLUDES (<) — exclusive, no gap, no double-cover.
    # Measure the exact trgm so the equality case is deterministic. The 0.85 embedding
    # keeps the pair in the link band, so only the title gate can exclude it.
    from ocellio.curator.consolidation import scan_candidates_for_node
    s, p = await _pair(pool, "Marine biology basics", "Marine ecology basics", 0.85)
    async with pool.acquire() as conn:
        t = float(await conn.fetchval(
            "SELECT similarity($1::text, $2::text)", s["title"], p["title"]))
    assert 0.0 < t < 1.0
    # linking at merge_title_threshold == t: `similarity < t` is FALSE at equality → excluded
    assert await scan_link_candidates_for_node(
        pool, node_id=s["id"], merge_title_threshold=t) == []
    # consolidation at title_threshold == t: `similarity >= t` is TRUE at equality → merge candidate
    cands = await scan_candidates_for_node(pool, node_id=s["id"], title_threshold=t)
    assert any({c.into_id, c.from_id} == {str(s["id"]), str(p["id"])} for c in cands)


async def test_scan_excludes_pair_with_pending_merge(pool):
    # Disjointness: a pair holding a PENDING merge proposal must never also become a
    # link candidate, even when its CURRENT embeddings sit in the link band (band
    # membership is time-varying — a re-embed can drift a merge-band pair down into
    # the link band while the merge proposal persists). Mirrors
    # test_retrieval_feedback.py::test_pending_merge_blocks_link for S3-B.
    from ocellio.curator import proposals as P
    s, p = await _pair(pool, "Mitochondria energy production", "Golgi apparatus transport", 0.85)
    into, frm = sorted([str(s["id"]), str(p["id"])])
    await P.create_proposal(
        pool, action_type="merge", payload={"into_id": into, "from_id": frm},
        confidence=0.95, proposed_by="consolidation",
        target_refs=[s["id"], p["id"]], context="dev")
    assert await scan_link_candidates_for_node(pool, node_id=s["id"]) == []
    # the guard is context-scoped: a pending merge in ANOTHER context must not block
    async with pool.acquire() as conn:
        await conn.execute("UPDATE proposals SET context='other' WHERE action_type='merge'")
    cands = await scan_link_candidates_for_node(pool, node_id=s["id"])
    assert len(cands) == 1


async def test_drift_after_pending_merge_stages_no_link(pool):
    # End-to-end drift reproduction: merge staged at high cosine, then the pair is
    # re-embedded (+ title drift) down into the LINK band and the curator re-runs.
    # The stale merge must keep holding the pair alone — NO link proposal appears.
    s, p = await _pair(pool, "Kubernetes ingress controller", "Service mesh sidecar proxy", 0.95)
    await W.drain_all(pool)
    async with pool.acquire() as conn:
        merges = await conn.fetchval(
            "SELECT count(*) FROM proposals WHERE action_type='merge' AND status='pending'")
    assert merges == 1                       # staged while the pair was in the merge band
    # drift: re-embed the peer into the link band + drift its title
    await _embed(pool, p["id"], 0.85)
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET title='Envoy proxy data plane' WHERE id=$1", p["id"])
        await Q.enqueue(conn, s["id"], "dev")  # simulate the re-embed re-trigger
        await Q.enqueue(conn, p["id"], "dev")
    await W.drain_all(pool)
    async with pool.acquire() as conn:
        links = await conn.fetchval(
            "SELECT count(*) FROM proposals WHERE action_type='link' AND status='pending'")
        merges = await conn.fetchval(
            "SELECT count(*) FROM proposals WHERE action_type='merge' AND status='pending'")
    assert links == 0                        # disjointness held through the drift
    assert merges == 1                       # only the stale merge holds the pair


async def test_scan_excludes_secret_peer(pool):
    s, _ = await _pair(pool, "Public subject", "Hidden credential", 0.85, peer_kind="secret")
    assert await scan_link_candidates_for_node(pool, node_id=s["id"]) == []


async def test_scan_secret_subject_returns_none(pool):
    s, _ = await _pair(pool, "Hidden subject", "Public peer", 0.85)
    # re-tag subject as secret
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET kind='secret' WHERE id=$1", s["id"])
    assert await scan_link_candidates_for_node(pool, node_id=s["id"]) == []


# --------------------------------------------------------------------------- #
# proposal + apply/revert
# --------------------------------------------------------------------------- #
async def test_run_linking_creates_weak_mentions_proposal(pool):
    s, p = await _pair(pool, "Run linking subject", "Run linking peer", 0.85)
    props = await run_linking_for_node(pool, node_id=s["id"], context="dev")
    assert len(props) == 1
    prop = props[0]
    assert prop["action_type"] == "link"
    assert prop["status"] == "pending"           # conservative governance
    assert prop["proposed_by"] == "linking"
    assert prop["payload"]["label"] == "mentions"
    assert set(prop["target_refs"]) == {str(s["id"]), str(p["id"])}


# --------------------------------------------------------------------------- #
# LLM relation-naming (S3-B+): opt-in, drop-on-no-link, fail-soft to mentions
# --------------------------------------------------------------------------- #
async def test_run_linking_uses_llm_named_label(pool):
    s, p = await _pair(pool, "Photosynthesis overview", "Chloroplast structure", 0.85)
    namer = FakeRelationNamer(NamingResult(link=True, label="part_of", llm_confidence=0.91))
    props = await run_linking_for_node(pool, node_id=s["id"], context="dev", namer=namer)
    assert len(props) == 1
    assert props[0]["payload"]["label"] == "part_of"
    assert props[0]["payload"]["named_by"] == "llm"
    assert props[0]["proposed_by"] == "linking-llm"
    assert props[0]["status"] == "pending"               # governance still conservative
    assert len(namer.calls) == 1
    # the namer was offered a bounded vocabulary including the base relations
    assert "part_of" in namer.calls[0]["candidate_labels"]


async def test_run_linking_drops_candidate_on_no_link(pool):
    s, _ = await _pair(pool, "Photosynthesis overview", "Chloroplast structure", 0.85)
    namer = FakeRelationNamer(NamingResult(link=False, label=None))
    assert await run_linking_for_node(pool, node_id=s["id"], context="dev", namer=namer) == []


async def test_run_linking_namer_error_falls_back_to_mentions(pool):
    s, _ = await _pair(pool, "Photosynthesis overview", "Chloroplast structure", 0.85)

    def boom(**_kw):
        raise RuntimeError("llm down")

    props = await run_linking_for_node(
        pool, node_id=s["id"], context="dev", namer=FakeRelationNamer(boom))
    assert len(props) == 1
    assert props[0]["payload"]["label"] == "mentions"
    assert props[0]["proposed_by"] == "linking"


async def test_run_linking_secret_pair_never_calls_namer(pool):
    s, _ = await _pair(pool, "Public subject node", "Hidden secret peer", 0.85, peer_kind="secret")
    namer = FakeRelationNamer(NamingResult(link=True, label="part_of"))
    props = await run_linking_for_node(pool, node_id=s["id"], context="dev", namer=namer)
    assert props == [] and namer.calls == []


async def test_run_linking_caps_llm_calls_rest_fall_back(pool):
    # subject + 4 in-band peers; cap=2 → exactly 2 named, the tail → mechanical mentions
    s = await _n(pool, "Subject anchor topic")
    await _embed(pool, s["id"], 1.0)
    peers = []
    for title, cos in [("Alpha facet one", 0.88), ("Beta facet two", 0.86),
                       ("Gamma facet three", 0.84), ("Delta facet four", 0.82)]:
        p = await _n(pool, title)
        await _embed(pool, p["id"], cos)
        peers.append(p)
    fake = FakeRelationNamer(NamingResult(link=True, label="depends_on", llm_confidence=0.8))
    props = await run_linking_for_node(pool, node_id=s["id"], context="dev",
                                       namer=fake, max_llm_calls=2)
    assert len(fake.calls) == 2           # only the top-2 by cosine were named
    assert len(props) == 4                # all four still produced a proposal
    named = [p for p in props if p["proposed_by"] == "linking-llm"]
    weak = [p for p in props if p["proposed_by"] == "linking"]
    assert len(named) == 2 and all(p["payload"]["label"] == "depends_on" for p in named)
    assert len(weak) == 2 and all(p["payload"]["label"] == "mentions" for p in weak)


async def test_apply_named_link_creates_edge_with_named_label(pool):
    # the named label must survive canonicalization into a real edge on apply
    s, _ = await _pair(pool, "Indexing strategy", "Query planner internals", 0.85)
    namer = FakeRelationNamer(NamingResult(link=True, label="depends_on", llm_confidence=0.9))
    prop = (await run_linking_for_node(pool, node_id=s["id"], context="dev", namer=namer))[0]
    assert prop["payload"]["label"] == "depends_on"
    await apply_proposal(pool, prop, decided_by="t", status="approved")
    async with pool.acquire() as conn:
        labels = [r["label"] for r in await conn.fetch(
            "SELECT label FROM edges WHERE valid_to IS NULL")]
    assert labels == ["depends_on"]


async def test_naming_upgrades_existing_mechanical_mentions_in_place(pool):
    # rollout path: a mechanical 'mentions' proposal exists, then naming is enabled
    s, p = await _pair(pool, "Onboarding guide", "Access provisioning steps", 0.85)
    first = (await run_linking_for_node(pool, node_id=s["id"], context="dev"))[0]
    assert first["proposed_by"] == "linking" and first["payload"]["label"] == "mentions"
    namer = FakeRelationNamer(NamingResult(link=True, label="depends_on", llm_confidence=0.9))
    again = (await run_linking_for_node(pool, node_id=s["id"], context="dev", namer=namer))[0]
    assert again["id"] == first["id"]                 # upgraded IN PLACE, not duplicated
    assert again["payload"]["label"] == "depends_on" and again["proposed_by"] == "linking-llm"
    async with pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM proposals WHERE action_type='link' AND status='pending'") == 1


async def test_naming_no_link_retracts_existing_mentions(pool):
    s, _ = await _pair(pool, "Random note A", "Unrelated note B", 0.85)
    first = (await run_linking_for_node(pool, node_id=s["id"], context="dev"))[0]
    namer = FakeRelationNamer(NamingResult(link=False, label=None))
    out = await run_linking_for_node(pool, node_id=s["id"], context="dev", namer=namer)
    assert out == []
    async with pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM proposals WHERE action_type='link' AND status='pending'") == 0
        assert (await conn.fetchval(
            "SELECT status FROM proposals WHERE id=$1", first["id"])) == "rejected"


async def test_naming_skips_already_named_pair_without_recall(pool):
    s, _ = await _pair(pool, "Service A overview", "Service B contract", 0.85)
    await run_linking_for_node(pool, node_id=s["id"], context="dev",
                               namer=FakeRelationNamer(NamingResult(link=True, label="depends_on")))
    second = FakeRelationNamer(NamingResult(link=True, label="implements"))
    out = await run_linking_for_node(pool, node_id=s["id"], context="dev", namer=second)
    assert second.calls == []                          # already named → not re-called
    assert out[0]["payload"]["label"] == "depends_on"  # original named label preserved


async def test_apply_link_creates_edge_then_revert_invalidates(pool):
    s, p = await _pair(pool, "Apply link subject", "Apply link peer", 0.85)
    prop = (await run_linking_for_node(pool, node_id=s["id"], context="dev"))[0]

    applied = await apply_proposal(pool, prop, decided_by="t", status="approved")
    assert applied["status"] == "approved"
    async with pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM edges WHERE valid_to IS NULL AND label='mentions'") == 1

    reverted = await revert_proposal(pool, applied, actor="t")
    assert reverted["status"] == "reverted"
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM edges WHERE valid_to IS NULL") == 0


# --------------------------------------------------------------------------- #
# worker end-to-end + embed-completion re-trigger
# --------------------------------------------------------------------------- #
async def test_worker_drains_into_single_link_proposal(pool):
    s, p = await _pair(pool, "Plate tectonics theory", "Volcanic hotspot mechanism", 0.85)
    # both create-triggers are queued; draining runs consolidation + linking per node.
    # Both nodes' linking runs propose the same pair → dedup → exactly one proposal.
    await W.drain_all(pool)
    async with pool.acquire() as conn:
        links = await conn.fetchval(
            "SELECT count(*) FROM proposals WHERE action_type='link' AND status='pending'")
        merges = await conn.fetchval(
            "SELECT count(*) FROM proposals WHERE action_type='merge' AND status='pending'")
        assert await Q.pending_count(conn) == 0
    assert links == 1
    assert merges == 0   # 0.85 is below the merge band, titles are distinct


async def test_worker_title_dup_proposes_merge_not_link(pool):
    # near-identical titles + embedding in the link band: consolidation proposes a
    # merge, linking must NOT also propose a link (bands disjoint in BOTH dimensions).
    await _pair(pool, "Photosynthesis light reactions", "Photosynthesis light reaction", 0.85)
    await W.drain_all(pool)
    async with pool.acquire() as conn:
        merges = await conn.fetchval(
            "SELECT count(*) FROM proposals WHERE action_type='merge' AND status='pending'")
        links = await conn.fetchval(
            "SELECT count(*) FROM proposals WHERE action_type='link' AND status='pending'")
    assert merges == 1
    assert links == 0


async def test_embed_completion_retriggers_curator(pool):
    from ocellio.embed.client import StubEmbedder
    from ocellio.embed.worker import run_once as embed_run_once

    n = await _n(pool, "Embed retrigger probe")
    await W.drain_all(pool)                       # clear the create-time trigger
    async with pool.acquire() as conn:
        assert await Q.pending_count(conn) == 0

    embedded = await embed_run_once(pool, StubEmbedder(dim=1024))
    assert embedded >= 1
    async with pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM curator_queue WHERE node_id=$1 AND processed_at IS NULL",
            n["id"]) == 1
