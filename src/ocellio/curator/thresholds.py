"""Curator detection thresholds — single source of truth for the merge/link bands.

Consolidation (S3-A) proposes a MERGE when a pair is a near-duplicate by EITHER
signal: embedding cosine >= MERGE_SIM_THRESHOLD, or pg_trgm title similarity >=
TITLE_MERGE_THRESHOLD. Linking (S3-B) proposes a weak LINK only for pairs that are
related but NOT a merge candidate on EITHER axis — i.e. embedding cosine in
[LINK_MIN, MERGE_SIM_THRESHOLD) AND title trgm < TITLE_MERGE_THRESHOLD.

These live in a neutral module (imported by both mechanics, neither imports the
other) so the two disjointness axes can never silently drift apart — tuning a merge
threshold here moves consolidation's merge band AND linking's exclusion together.

A third consumer, `retrieval_feedback._SCAN_SQL`, also binds TITLE_MERGE_THRESHOLD
(as `merge_title_threshold`) to exclude co-retrieved pairs at/above the merge-title
band, so a pair is never proposed as a link when it should instead be a merge.
"""

# Embedding cosine at/above which a pair is a MERGE candidate (>= is merge).
MERGE_SIM_THRESHOLD = 0.92

# pg_trgm title similarity at/above which a pair is a MERGE candidate (the title
# fallback that catches near-dups lacking embeddings). Was 0.55 — that fired on
# SERIES content, not duplicates: Weekly Reports across weeks (sim 0.76-0.88),
# parallel items ("... Token@laptop-agent" families, sim 0.56-0.61), version chains
# (v0.1->v0.2->v0.3, actually `supersedes`). Raised to 0.80 so the title fallback
# only catches near-verbatim duplicates; series pairs additionally get a dedicated
# structural guard (consolidation.is_series_pair) so date/version-tagged titles
# never merge regardless of trgm score. See ADR 2026-08-01, Entscheidung 2.
#
# Side-effect on linking's exclusion band (see module docstring): raising this
# constant also raises the trgm cutoff that keeps a pair OUT of the link band, so
# pairs with title trgm in [0.55, 0.80) that used to be merge-only are now
# LINK-eligible (still gated by the separate embedding-cosine band, LINK_MIN..
# MERGE_SIM_THRESHOLD). That is intentional: those pairs were exactly the junk
# merges above — they were never real duplicates, so demoting them to a weak,
# reversible `mentions` link (or excluding them if also below LINK_MIN) is the
# correct outcome, not a regression.
TITLE_MERGE_THRESHOLD = 0.80

# Embedding cosine at/above which a pair is LINK-worthy (related). The link band is
# [LINK_MIN, MERGE_SIM_THRESHOLD): related but below the merge threshold.
LINK_MIN = 0.78
