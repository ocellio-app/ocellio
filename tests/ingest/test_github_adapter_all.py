"""Adapter-Tests: parse_push_all / PushMeta / erweiterte Referenz-Erkennung (Spec §6.3 Schritt 5)."""
from __future__ import annotations

from ocellio.ingest.adapters.github import (
    ParsedCommit,
    PushMeta,
    parse_entity_refs,
    parse_push_all,
)

U1 = "06a2025f-03f1-7f4d-8000-42c05f873b26"
U2 = "06a3405e-7e4c-70f4-8000-e10948555506"
S1 = U1[-8:]            # "5f873b26" — Kurz-ID = letzte 8 Hex der UUID
SHA1 = "a" * 40
SHA2 = "b" * 40


# ------------------------------------------------------------------ Trailer-Formen

def test_trailer_short_id_lowercased():
    assert parse_entity_refs(f"feat: x\n\nRefs: {S1.upper()}") == [S1]


def test_trailer_closes_acts_like_refs():
    assert parse_entity_refs(f"fix: y\n\nCloses: {S1}") == [S1]


def test_trailer_comma_list_with_mixed_prefix_and_forms():
    msg = f"feat\n\nRefs: {S1}, ocellio:{U1} ,{U2}"
    assert parse_entity_refs(msg) == [S1, U1, U2]


def test_trailer_case_insensitive_and_indented():
    assert parse_entity_refs(f"x\n\n   reFS:{S1}") == [S1]


def test_trailer_must_start_a_line():
    assert parse_entity_refs(f"see Refs: {S1} in text") == []


def test_trailer_hyphenated_short_token_kept_raw():
    tok = "8000-42c05f873b26"
    assert parse_entity_refs(f"x\n\nRefs: {tok.upper()}") == [tok]


def test_trailer_sha40_is_not_a_token():
    assert parse_entity_refs(f"x\n\nRefs: {SHA1}") == []


def test_trailer_too_short_token_ignored():
    assert parse_entity_refs("x\n\nRefs: abcdef1") == []


def test_trailer_crlf_line_endings():
    assert parse_entity_refs(f"x\r\n\r\nRefs: {S1}\r\n") == [S1]


# ------------------------------------------------------------------ URL + Legacy

def test_entity_url_full_uuid():
    msg = f"docs: see https://ocellio.example.org/entities/{U1.upper()} for the ADR"
    assert parse_entity_refs(msg) == [U1]


def test_entity_url_http_host_port_and_trailing_query():
    assert parse_entity_refs(f"http://localhost:8000/entities/{U1}?tab=graph") == [U1]


def test_entity_url_requires_full_uuid():
    assert parse_entity_refs(f"https://ocellio.example.org/entities/{S1}") == []


def test_legacy_bracket_forms_and_ocellio_prefix():
    assert parse_entity_refs(f"[[{U1}]] [[entities:{U2}]]") == [U1, U2]
    assert parse_entity_refs(f"x\n\nRefs: ocellio:{U1}") == [U1]


def test_order_preserved_and_dedup_across_forms():
    msg = (f"touch [[{U2}]]\n\nRefs: {S1}, {U1}\n"
           f"Closes: {U2}\nhttps://h/entities/{U1}")
    assert parse_entity_refs(msg) == [U2, S1, U1]


# ------------------------------------------------------------------ parse_push_all

def _commit(sha: str, message: str, *, distinct: bool = True) -> dict:
    return {"id": sha, "message": message, "distinct": distinct,
            "url": f"https://github.com/acme-org/ocellio/commit/{sha}",
            "timestamp": "2026-09-10T10:00:00Z",
            "author": {"name": "n", "email": "n@x"}}


def _payload(commits: list[dict], *, ref: str = "refs/heads/main",
             default_branch: str = "main", **extra) -> dict:
    p = {
        "ref": ref, "before": "0" * 40, "after": SHA2,
        "compare": "https://github.com/acme-org/ocellio/compare/000...fff",
        "forced": False, "deleted": False,
        "repository": {"full_name": "acme-org/ocellio", "default_branch": default_branch},
        "pusher": {"name": "owner"}, "installation": {"id": 4711},
        "commits": commits,
    }
    p.update(extra)
    return p


def test_parse_push_all_meta_default_branch():
    meta, _ = parse_push_all(_payload([]))
    assert isinstance(meta, PushMeta)
    assert meta == PushMeta(
        repo="acme-org/ocellio", ref="refs/heads/main", branch="main",
        is_default_branch=True, before="0" * 40, after=SHA2,
        compare="https://github.com/acme-org/ocellio/compare/000...fff",
        forced=False, deleted=False, pusher="owner", installation_id=4711)


def test_parse_push_all_nested_branch_is_not_default():
    meta, _ = parse_push_all(_payload([], ref="refs/heads/feat/github-app"))
    assert meta.branch == "feat/github-app"
    assert meta.is_default_branch is False


def test_parse_push_all_tag_ref_branch_from_ref():
    meta, _ = parse_push_all(
        _payload([], ref="refs/tags/v2.0.0a30", default_branch="v2.0.0a30"))
    assert meta.branch == "v2.0.0a30"
    assert meta.is_default_branch is False


def test_parse_push_all_deleted_forced_and_installation_string_id():
    meta, _ = parse_push_all(
        _payload([], deleted=True, forced=True, installation={"id": "99"}))
    assert (meta.deleted, meta.forced, meta.installation_id) == (True, True, 99)


def test_parse_push_all_missing_optional_fields():
    meta, commits = parse_push_all(
        {"ref": "refs/heads/main", "repository": {"full_name": "a/b"}})
    assert meta.installation_id is None
    assert meta.is_default_branch is False
    assert (meta.before, meta.after, meta.compare, meta.pusher) == ("", "", "", "")
    assert commits == []


def test_parse_push_all_returns_all_commits_with_sha_url_distinct():
    _, commits = parse_push_all(_payload([
        _commit(SHA1, "chore: no ref"),
        _commit(SHA2, f"feat: x\n\nRefs: {S1}", distinct=False),
    ]))
    assert [c.sha for c in commits] == [SHA1, SHA2]
    assert commits[0].refs == [] and commits[0].distinct is True
    assert commits[1].refs == [S1] and commits[1].distinct is False
    assert commits[1].short_sha == SHA2[:12]
    assert commits[1].url == f"https://github.com/acme-org/ocellio/commit/{SHA2}"
    assert commits[1].title == "feat: x"
    assert commits[1].properties["branch"] == "main"
    assert commits[1].properties["repo"] == "acme-org/ocellio"
    assert commits[1].properties["sha"] == SHA2


def test_parsed_commit_defaults_are_backwards_compatible():
    pc = ParsedCommit(title="t", body="b", properties={"sha": "x"}, refs=[])
    assert (pc.sha, pc.short_sha, pc.url, pc.distinct) == ("", "", "", True)
