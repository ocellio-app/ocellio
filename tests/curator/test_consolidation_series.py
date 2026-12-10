"""Series-guard + raised title-merge threshold (ADR 2026-08-01, Entscheidung 2).

`is_series_pair` protects dated reports and version chains from being proposed as
merge duplicates regardless of similarity score. Independently, TITLE_MERGE_THRESHOLD
moved 0.55 -> 0.80 so the pg_trgm title fallback only catches near-verbatim dups —
the two together kill the junk-merge classes the backlog analysis found (Weekly
Reports across weeks, parallel "...Token@host" families, v0.1->v0.2->v0.3 chains).
"""
from ocellio.core.nodes import create_node
from ocellio.curator import proposals as P
from ocellio.curator.consolidation import (
    is_series_pair,
    run_consolidation,
    scan_consolidation_candidates,
)
from ocellio.curator.thresholds import TITLE_MERGE_THRESHOLD
from ocellio.domain.events import CreateNode


async def _n(pool, title, context="dev"):
    return await create_node(pool, CreateNode(title=title, context=context), actor="t")


# --------------------------------------------------------------------------- #
# is_series_pair — pure function, real-world fixtures from the backlog analysis
# --------------------------------------------------------------------------- #
def test_dated_weekly_reports_are_a_series_pair():
    assert is_series_pair(
        "Weekly Lint Report 2026-05-16", "Weekly Lint Report 2026-06-15") is True


def test_version_chain_konzept_is_a_series_pair():
    assert is_series_pair(
        "Konzept: Ocellio Puls-Feed Governance (v0.2)",
        "Konzept: Ocellio Puls-Feed Governance (v0.3)") is True


def test_version_chain_produkt_these_is_a_series_pair():
    assert is_series_pair(
        "Produkt-These: Wissensgraph als Standard (v0.1)",
        "Produkt-These: Wissensgraph als Standard (v0.2)") is True


def test_token_family_without_series_tokens_is_not_a_series_pair():
    # No date/version tokens on either side — this junk class dies via the raised
    # 0.80 title threshold instead (see test_title_threshold_kills_low_sim_junk_pair).
    assert is_series_pair(
        "secret: GitHub Token@laptop-agent", "secret: Wiki Token@laptop-agent") is False


def test_same_version_copy_is_not_a_series_pair():
    # Identical version token on both sides -> genuine near-duplicate, merge allowed.
    assert is_series_pair("Konzept X (v0.2)", "Konzept X (v0.2) Kopie") is False


# --------------------------------------------------------------------------- #
# series guard wired into the candidate pass (both embedding + trgm sources feed
# the same Python _add pass in scan_consolidation_candidates)
# --------------------------------------------------------------------------- #
async def test_scan_skips_dated_series_pair_despite_high_trgm_similarity(pool):
    await _n(pool, "Weekly Lint Report 2026-05-16")
    await _n(pool, "Weekly Lint Report 2026-06-15")
    # low title_threshold: trgm similarity is high (nearly identical strings), so
    # without the series guard this pair WOULD be a candidate. is_series_pair alone
    # must be what excludes it.
    cands = await scan_consolidation_candidates(pool, context="dev", title_threshold=0.3)
    assert cands == []


async def test_scan_skips_version_chain_pair_despite_high_trgm_similarity(pool):
    await _n(pool, "Konzept: Ocellio Puls-Feed Governance (v0.2)")
    await _n(pool, "Konzept: Ocellio Puls-Feed Governance (v0.3)")
    cands = await scan_consolidation_candidates(pool, context="dev", title_threshold=0.3)
    assert cands == []


async def test_scan_allows_same_version_copy_pair(pool):
    # Counter-proof: identical version token -> is_series_pair is False -> the pair
    # is still a valid merge candidate (real near-duplicate, not a series neighbour).
    await _n(pool, "Konzept X (v0.2)")
    await _n(pool, "Konzept X (v0.2) Kopie")
    cands = await scan_consolidation_candidates(pool, context="dev", title_threshold=0.3)
    assert len(cands) == 1


# --------------------------------------------------------------------------- #
# raised TITLE_MERGE_THRESHOLD (0.55 -> 0.80): kills the non-series junk-merge
# class (parallel "...Token@host" families, sim 0.56-0.61 per the ADR) even
# though is_series_pair does NOT fire for them (no date/version tokens).
# --------------------------------------------------------------------------- #
async def test_title_threshold_kills_low_sim_junk_pair_without_series_tokens(pool):
    a = await _n(pool, "secret: GitHub Token@laptop-agent")
    b = await _n(pool, "secret: Wiki Token@laptop-agent")
    assert is_series_pair(a["title"], b["title"]) is False  # confirms it's the threshold, not the guard

    async with pool.acquire() as conn:
        t = float(await conn.fetchval(
            "SELECT similarity($1::text, $2::text)", a["title"], b["title"]))
    assert 0.0 < t < TITLE_MERGE_THRESHOLD  # sanity: below the new 0.80 bar

    # at the new default threshold (0.80) this pair no longer surfaces as a candidate
    cands = await scan_consolidation_candidates(pool, context="dev")
    assert cands == []

    # proof it's the threshold that matters here: lowering it to at/below the
    # measured similarity resurfaces exactly this pair
    cands_low = await scan_consolidation_candidates(pool, context="dev", title_threshold=t)
    assert len(cands_low) == 1


# --------------------------------------------------------------------------- #
# end-to-end: scanning a context seeded only with series-neighbour nodes
# produces zero proposals
# --------------------------------------------------------------------------- #
async def test_end_to_end_scan_over_series_nodes_yields_zero_proposals(pool):
    for title in [
        "Weekly Lint Report 2026-05-16",
        "Weekly Lint Report 2026-06-15",
        "Weekly Lint Report 2026-06-22",
        "Konzept: Ocellio Puls-Feed Governance (v0.2)",
        "Konzept: Ocellio Puls-Feed Governance (v0.3)",
    ]:
        await _n(pool, title)
    # deliberately inclusive title_threshold: proves the series guard alone (not the
    # threshold) is what keeps every pairwise combination out of the proposal set
    props = await run_consolidation(pool, context="dev", title_threshold=0.3)
    assert props == []
    assert await P.count_proposals(pool, status="pending") == 0
