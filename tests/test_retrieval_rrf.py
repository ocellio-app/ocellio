# tests/test_retrieval_rrf.py
from uuid import uuid4
import pytest
from ocellio.retrieval.rrf import rrf_fuse, SearchHit


def _hit(uid, score):
    return {"node": {"id": uid, "title": f"node-{uid}"}, "score": score}


def test_rrf_merge_distinct_lists():
    a = str(uuid4()); b = str(uuid4()); c = str(uuid4())
    lex = [_hit(a, 0.9), _hit(b, 0.5)]
    vec = [_hit(b, 0.8), _hit(c, 0.7)]
    hits = rrf_fuse(lex, vec, k=60)
    ids = [h.node["id"] for h in hits]
    assert set(ids) == {a, b, c}
    # b appears in both lists so must rank above a (lex-only) and c (vec-only)
    b_idx = ids.index(b)
    assert b_idx == 0


def test_rrf_single_list_ordering():
    ids = [str(uuid4()) for _ in range(4)]
    lex = [_hit(i, 1.0 - j * 0.1) for j, i in enumerate(ids)]
    hits = rrf_fuse(lex, [], k=60)
    # with only lex list, order must follow lex rank
    assert [h.node["id"] for h in hits] == ids


def test_rrf_empty_lists():
    assert rrf_fuse([], [], k=60) == []


def test_rrf_returns_searchhit_instances():
    a = str(uuid4())
    hits = rrf_fuse([_hit(a, 1.0)], [], k=60)
    assert isinstance(hits[0], SearchHit)
    assert hits[0].score > 0
    assert hits[0].lexical_rank == 1
    assert hits[0].vector_rank is None


def test_rrf_scores_are_positive():
    ids = [str(uuid4()) for _ in range(3)]
    lex = [_hit(i, 0.5) for i in ids]
    vec = [_hit(i, 0.5) for i in reversed(ids)]
    hits = rrf_fuse(lex, vec, k=60)
    assert all(h.score > 0 for h in hits)


def test_rrf_k_parameter_affects_scores():
    a = str(uuid4())
    hits_k1  = rrf_fuse([_hit(a, 1.0)], [], k=1)
    hits_k60 = rrf_fuse([_hit(a, 1.0)], [], k=60)
    # k=1 → 1/(1+1) = 0.5; k=60 → 1/61 ≈ 0.016; k=1 must score higher
    assert hits_k1[0].score > hits_k60[0].score
