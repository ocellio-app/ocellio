"""S5-P2 Task 1: settings-driven auto-apply for link proposals (ADR 2026-08-01).

`from_settings` turns the curator flags into a GovernanceConfig; `run_linking_for_node`
gains an `auto_threshold` param that DROPS sub-threshold candidates (no proposal) while
at/above-threshold candidates flow through submit_proposal's existing route() → auto_apply
path (creating the reversible `mentions` edge immediately). Flag OFF (auto_threshold None,
empty config) is the unchanged legacy behaviour: stage as pending, no edge.

Fixture pattern (unit vector embeddings) copied from tests/curator/test_linking.py.
"""
import math
from types import SimpleNamespace

from ocellio.core.nodes import create_node
from ocellio.curator.governance import from_settings, route
from ocellio.curator.linking import run_linking_for_node
from ocellio.curator.relation_namer import FakeRelationNamer, NamingResult
from ocellio.domain.events import CreateNode


async def _n(pool, title, kind=None):
    return await create_node(pool, CreateNode(title=title, kind=kind, context="dev"), actor="t")


def _unit_vec(cos: float, dim: int = 1024) -> str:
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


async def _pair(pool, sub_title, peer_title, peer_cos):
    s = await _n(pool, sub_title)
    p = await _n(pool, peer_title)
    await _embed(pool, s["id"], 1.0)
    await _embed(pool, p["id"], peer_cos)
    return s, p


def _cfg(flag: bool, thresh: float = 0.80):
    return from_settings(SimpleNamespace(
        curator_auto_apply_links=flag, curator_link_auto_threshold=thresh))


# --------------------------------------------------------------------------- #
# (d) from_settings → expected thresholds (pure unit)
# --------------------------------------------------------------------------- #
def test_from_settings_thresholds():
    assert _cfg(True, 0.80).auto_apply_thresholds == {"link": 0.80}
    assert _cfg(False).auto_apply_thresholds == {}
    # production default (curator_auto_apply_links defaults True) auto-applies links
    from ocellio.settings import Settings
    assert from_settings(Settings()).auto_apply_thresholds == {"link": 0.80}


def test_route_link_at_exact_threshold_auto_applies():
    """Boundary (pure): route()'s >= is inclusive, so a link EXACTLY at the
    configured threshold auto-applies rather than staging."""
    assert route("link", 0.80, _cfg(True, 0.80)) == "auto_apply"
    assert route("link", 0.7999, _cfg(True, 0.80)) == "pending"


# --------------------------------------------------------------------------- #
# (a) at/above threshold → auto_applied + active mentions edge
# --------------------------------------------------------------------------- #
async def test_auto_apply_above_threshold_applies_and_creates_edge(pool):
    s, _ = await _pair(pool, "Photosynthesis overview", "Chloroplast structure", 0.85)
    config = _cfg(True, 0.80)
    at = config.auto_apply_thresholds.get("link")
    props = await run_linking_for_node(
        pool, node_id=s["id"], context="dev", config=config, auto_threshold=at)
    assert len(props) == 1
    assert props[0]["action_type"] == "link"
    assert props[0]["status"] == "auto_applied"
    assert props[0]["payload"]["label"] == "mentions"
    async with pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM edges WHERE valid_to IS NULL AND label='mentions'") == 1


# --------------------------------------------------------------------------- #
# (b) below threshold → dropped: no proposal, no edge
# --------------------------------------------------------------------------- #
async def test_below_threshold_dropped_no_proposal_no_edge(pool):
    # sim 0.79 sits in the link band [0.78, 0.92) but below the 0.80 auto threshold.
    s, _ = await _pair(pool, "Mitochondria energy production", "Ribosome assembly pathway", 0.79)
    config = _cfg(True, 0.80)
    at = config.auto_apply_thresholds.get("link")
    props = await run_linking_for_node(
        pool, node_id=s["id"], context="dev", config=config, auto_threshold=at)
    assert props == []
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM proposals WHERE action_type='link'") == 0
        assert await conn.fetchval("SELECT count(*) FROM edges WHERE valid_to IS NULL") == 0


# --------------------------------------------------------------------------- #
# (c) flag OFF → legacy: staged pending, no edge
# --------------------------------------------------------------------------- #
async def test_flag_off_stages_pending_no_edge(pool):
    s, _ = await _pair(pool, "Volcanic hotspot mechanism", "Plate tectonics theory", 0.85)
    config = _cfg(False)
    at = config.auto_apply_thresholds.get("link")   # None → legacy staging path
    assert at is None
    props = await run_linking_for_node(
        pool, node_id=s["id"], context="dev", config=config, auto_threshold=at)
    assert len(props) == 1
    assert props[0]["status"] == "pending"
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM edges WHERE valid_to IS NULL") == 0


# --------------------------------------------------------------------------- #
# (b) candidate EXACTLY at the threshold → auto-applied + edge. The threshold is
# bound to the MEASURED cosine so pgvector float noise can't push the pair just
# under (pattern: tests/curator/test_consolidation_series.py).
# --------------------------------------------------------------------------- #
async def test_candidate_at_exact_threshold_auto_applies_and_creates_edge(pool):
    s, p = await _pair(pool, "Exact threshold subject", "Exact threshold peer", 0.85)
    async with pool.acquire() as conn:
        sim = float(await conn.fetchval(
            "SELECT 1.0 - (es.vector <=> eo.vector) FROM embeddings es, embeddings eo "
            "WHERE es.node_id=$1 AND eo.node_id=$2", s["id"], p["id"]))
    config = _cfg(True, sim)                         # threshold == measured sim
    props = await run_linking_for_node(
        pool, node_id=s["id"], context="dev", config=config, auto_threshold=sim)
    assert len(props) == 1
    assert props[0]["status"] == "auto_applied"      # >= is inclusive at the boundary
    async with pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM edges WHERE valid_to IS NULL AND label='mentions'") == 1


# --------------------------------------------------------------------------- #
# Namer-path consistency (Plan T1 regression): the sub-threshold DROP happens
# BEFORE the namer path too — a dropped candidate never reaches the namer.
# --------------------------------------------------------------------------- #
async def test_sub_threshold_drop_precedes_namer_path(pool):
    # sim 0.79 sits in the link band but below the 0.80 auto threshold → dropped.
    s, _ = await _pair(pool, "Mitochondria energy production", "Ribosome assembly pathway", 0.79)
    config = _cfg(True, 0.80)
    namer = FakeRelationNamer(NamingResult(link=True, label="depends_on", llm_confidence=0.9))
    props = await run_linking_for_node(
        pool, node_id=s["id"], context="dev", namer=namer, config=config,
        auto_threshold=0.80)
    assert props == []
    assert namer.calls == []          # dropped before the naming loop — never called
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM proposals WHERE action_type='link'") == 0
