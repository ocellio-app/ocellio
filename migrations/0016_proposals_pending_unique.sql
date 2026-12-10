-- 0016: curator merge/link disjointness — uniqueness backstop for PENDING proposals.
--
-- create_proposal deduped via SELECT-then-INSERT with no unique constraint, so
-- concurrent submits could stage identical pending rows (empirically: 4 concurrent
-- calls -> 4 identical pending proposals). Exact-array grouping below is sufficient
-- because every mechanic constructs target_refs deterministically ASCENDING
-- (linking: [src,dst] with src = smaller uuid7; consolidation: [into,from] with
-- into = older = smaller uuid7; retrieval-feedback: [a,b] with a < b — the
-- co_retrieval table invariant) and create_proposal sorts refs ascending before
-- insert from this release on. target_strings order is semantic AND deterministic
-- (alias: [scope, surface_form, canonical]) — never reordered.

-- 1) Defensive dedup of pre-existing duplicate pending rows: keep the earliest
--    (created_at, id) per key, delete the rest. id is uuid7 (time-sortable), so the
--    tuple comparison breaks created_at ties from same-instant concurrent inserts.
DELETE FROM proposals p
 USING proposals k
 WHERE p.status = 'pending' AND k.status = 'pending'
   AND k.action_type    = p.action_type
   AND k.context        = p.context
   AND k.target_refs    = p.target_refs
   AND k.target_strings = p.target_strings
   AND (k.created_at, k.id) < (p.created_at, p.id);

-- 2) At most ONE pending proposal per (action_type, context, target_refs,
--    target_strings). Partial: decided/historical rows never collide. Doubles as
--    the ON CONFLICT arbiter for create_proposal's race-proof insert.
CREATE UNIQUE INDEX proposals_pending_uniq
    ON proposals (action_type, context, target_refs, target_strings)
 WHERE status = 'pending';
