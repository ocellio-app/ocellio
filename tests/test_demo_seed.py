"""Demo seed (Release T, ADR-Nachtrag 06abbdf3): synthetic, reproducible data
for screenshots and the Playwright net — never production data.

The seed is expensive (~1000 writes through the real core paths), so one
module-scoped fixture seeds a dedicated database once and the tests read it.
A separate database keeps it away from the per-test DROP SCHEMA of the shared
`pool` fixture. Every test opens its own short-lived connection (asyncpg
connections are bound to the test's event loop).
"""
from __future__ import annotations

import asyncio
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
from cryptography.fernet import Fernet

from ocellio.curator.linking import LinkCandidate, _weak_rationale
from ocellio.db.migrate import migrate
from ocellio.db.pool import make_pool
from ocellio.integrations.github_app_status import project_connection_status
from ocellio.ops import demo_seed
from ocellio.ops.demo_seed import DemoTargetRefused, assert_local_target, seed_demo
from ocellio.ops.rebuild import rebuild_projection

NOW = datetime(2026, 9, 29, 14, 30, tzinfo=timezone.utc)
WINDOW_START = NOW - timedelta(days=14)
# Per test run, never stored: the key the demo GitHub App secret is sealed with.
WEBHOOK_KEY = Fernet.generate_key().decode()


def _with_db(dsn: str, name: str) -> str:
    parts = urlsplit(dsn)
    return urlunsplit(parts._replace(path=f"/{name}"))


async def _fresh_db(admin_dsn: str) -> str:
    name = f"demo_{uuid.uuid4().hex[:12]}"
    conn = await asyncpg.connect(admin_dsn)
    try:
        await conn.execute(f'CREATE DATABASE "{name}"')
    finally:
        await conn.close()
    return _with_db(admin_dsn, name)


async def _seeded_db(admin_dsn: str) -> tuple[str, demo_seed.SeedSummary]:
    dsn = await _fresh_db(admin_dsn)
    pool = await make_pool(dsn)
    try:
        await migrate(pool)
        summary = await seed_demo(pool, now=NOW, webhook_enc_key=WEBHOOK_KEY)
    finally:
        await pool.close()
    return dsn, summary


@pytest.fixture(scope="module")
def seeded(pg_dsn):
    return asyncio.run(_seeded_db(pg_dsn))


async def _fetch(dsn: str, sql: str, *args):
    conn = await asyncpg.connect(dsn)
    try:
        return await conn.fetch(sql, *args)
    finally:
        await conn.close()


async def _val(dsn: str, sql: str, *args):
    rows = await _fetch(dsn, sql, *args)
    return rows[0][0]


# --------------------------------------------------------------------------- counts

async def test_projects_and_sub_projects(seeded):
    dsn, summary = seeded
    projects = await _val(dsn, "SELECT count(*) FROM nodes WHERE kind='project' "
                               "AND status='active'")
    subs = await _val(dsn, "SELECT count(*) FROM edges e JOIN nodes s ON s.id=e.src_id "
                           "JOIN nodes d ON d.id=e.dst_id WHERE e.label='part_of' "
                           "AND e.valid_to IS NULL AND s.kind='project' AND d.kind='project'")
    assert 18 <= projects <= 22
    assert 2 <= subs <= 3
    assert len(summary.projects) == projects


async def test_entities_mixed_kinds_and_orphans(seeded):
    dsn, _ = seeded
    rows = await _fetch(dsn, "SELECT kind, count(*) AS n FROM nodes "
                             "WHERE kind NOT IN ('project','commit') GROUP BY kind")
    kinds = {r["kind"]: r["n"] for r in rows}
    assert 250 <= sum(kinds.values()) <= 400
    for kind in ("concept", "decision", "fact", "task", "document", "note", "config"):
        assert kinds.get(kind, 0) >= 5, kinds
    orphans = await _val(dsn, """
        SELECT count(*) FROM nodes n
         WHERE n.status='active' AND n.kind NOT IN ('project','commit','secret')
           AND NOT EXISTS (SELECT 1 FROM edges e WHERE e.src_id=n.id
                            AND e.label='part_of' AND e.valid_to IS NULL)""")
    assert orphans >= 10


# Cross by ADR N5 / Plan B5, formulated independently of the seed: active
# edge, no part_of, both ends active, no secret end, no commit source, and
# the top-level projects of both ends disjoint (a sub-project counts to its
# parent). The seed has one nesting level only, so "top" = N5's one level.
_CROSS_SQL = """
    WITH member AS (
      SELECT e.src_id AS node, coalesce(pp.dst_id, e.dst_id) AS top
        FROM edges e JOIN nodes p ON p.id = e.dst_id AND p.kind='project'
                                 AND p.status='active'
        LEFT JOIN edges pp ON pp.src_id = p.id AND pp.label='part_of'
                          AND pp.valid_to IS NULL
       WHERE e.label='part_of' AND e.valid_to IS NULL)
    SELECT count(*) FROM edges e
      JOIN nodes s ON s.id = e.src_id AND s.status='active'
                  AND s.kind NOT IN ('secret', 'commit')
      JOIN nodes d ON d.id = e.dst_id AND d.status='active' AND d.kind <> 'secret'
     WHERE e.label <> 'part_of' AND e.valid_to IS NULL
       AND EXISTS (SELECT 1 FROM member m WHERE m.node = e.src_id)
       AND EXISTS (SELECT 1 FROM member m WHERE m.node = e.dst_id)
       AND NOT EXISTS (SELECT 1 FROM member a JOIN member b ON a.top = b.top
                        WHERE a.node = e.src_id AND b.node = e.dst_id)"""


async def test_edges_cross_invalidated_and_reverted(seeded):
    dsn, summary = seeded
    cross = await _val(dsn, _CROSS_SQL)
    assert cross >= 15
    invalidated = await _val(dsn, "SELECT count(*) FROM events "
                                  "WHERE event_type='edge_invalidated'")
    reverted = await _val(dsn, "SELECT count(*) FROM events WHERE event_type='revert' "
                               "AND target='edge'")
    assert invalidated >= 3
    assert reverted >= 2
    # The printed figure is the one Puls shows as "Cross-Verbindungen": no
    # parent/sub-project links, nothing invalidated or reverted.
    assert summary.counts["cross_edges"] == cross


async def test_github_pushes_like_the_app_handler(seeded):
    dsn, _ = seeded
    pushes = await _fetch(dsn, "SELECT project_id, commit_count, commits FROM github_pushes")
    assert len(pushes) >= 8
    assert all(p["project_id"] is not None for p in pushes)
    commits = await _val(dsn, "SELECT count(*) FROM nodes WHERE kind='commit'")
    implements = await _val(dsn, "SELECT count(*) FROM edges WHERE label='implements' "
                                 "AND source='github'")
    assert commits >= 10
    assert implements >= commits
    # A typo'd trailer shows up as a skipped ref on the push line (Spec §6.3.5).
    skipped = await _val(dsn, "SELECT count(*) FROM github_pushes, "
                              "jsonb_array_elements(commits) c "
                              "WHERE jsonb_array_length(c->'skipped_refs') > 0")
    assert skipped >= 1


async def test_proposals_as_prod_governance_leaves_them(seeded):
    """Merges and promotions wait for a human; links never do under the prod
    defaults (settings: curator_auto_apply_links, threshold 0.80) — the linker
    auto-applies a candidate at/above the threshold and drops one below it
    (linking.run_linking_for_node), so no link proposal is ever pending."""
    dsn, _ = seeded
    rows = await _fetch(dsn, "SELECT action_type, count(*) AS n FROM proposals "
                             "WHERE status='pending' GROUP BY action_type")
    pending = {r["action_type"]: r["n"] for r in rows}
    assert pending.get("merge", 0) >= 1
    assert pending.get("promote", 0) >= 1
    assert pending.get("link", 0) == 0
    links = await _fetch(dsn, "SELECT status, confidence, proposed_by FROM proposals "
                              "WHERE action_type='link'")
    assert links
    assert {r["status"] for r in links} == {"auto_applied", "reverted"}
    assert all(r["confidence"] >= 0.80 and r["proposed_by"] == "linking" for r in links)
    decided = await _fetch(dsn, "SELECT DISTINCT status FROM proposals "
                                "WHERE status <> 'pending'")
    assert {"approved", "auto_applied"} <= {r["status"] for r in decided}


_MERGE_RATIONALE = re.compile(
    r"near-duplicate via (?:embedding|title) \(sim=(\d\.\d{3})\): '(.+)' → '(.+)'")


async def test_proposal_rationales_in_the_real_format(seeded):
    """/proposals and the Puls inbox show the rationale: same wording as
    consolidation.run_consolidation and linking._weak_rationale, titles in the
    real direction (link: smaller uuid7 = src; merge: from → into)."""
    dsn, _ = seeded
    rows = await _fetch(dsn, """
        SELECT p.action_type, p.confidence, p.rationale, p.payload,
               a.title AS a_title, b.title AS b_title
          FROM proposals p
          JOIN nodes a ON a.id = coalesce(p.payload->>'src_id', p.payload->>'from_id')::uuid
          JOIN nodes b ON b.id = coalesce(p.payload->>'dst_id', p.payload->>'into_id')::uuid
         WHERE p.action_type IN ('link', 'merge')""")
    kinds = {r["action_type"] for r in rows}
    assert kinds == {"link", "merge"}
    for r in rows:
        payload = r["payload"] if isinstance(r["payload"], dict) else json.loads(r["payload"])
        if r["action_type"] == "link":
            cand = LinkCandidate(src_id=payload["src_id"], dst_id=payload["dst_id"],
                                 src_title=r["a_title"], dst_title=r["b_title"],
                                 confidence=r["confidence"])
            assert r["rationale"] == _weak_rationale(cand)
            assert uuid.UUID(payload["src_id"]) < uuid.UUID(payload["dst_id"])
        else:
            m = _MERGE_RATIONALE.fullmatch(r["rationale"])
            assert m, r["rationale"]
            assert (float(m[1]), m[2], m[3]) == (round(r["confidence"], 3), r["a_title"],
                                                 r["b_title"])


async def test_github_app_as_the_manifest_flow_leaves_it(seeded):
    """Pushes only arrive for a configured app (the webhook is signed with its
    secret): the seed has one, so /integrations/github and the project badges
    show the connected state instead of "GitHub app missing"."""
    dsn, _ = seeded
    apps = await _fetch(dsn, "SELECT a.owner_login, a.webhook_secret_enc, "
                             "a.ping_received_at, a.created_at, a.updated_at, "
                             "i.account_login FROM github_app a, github_installations i")
    assert len(apps) == 1
    app = apps[0]
    assert app["owner_login"] == app["account_login"]
    assert Fernet(WEBHOOK_KEY.encode()).decrypt(bytes(app["webhook_secret_enc"]))
    assert app["ping_received_at"] is not None
    assert max(app["created_at"], app["updated_at"], app["ping_received_at"]) <= NOW
    conn = await asyncpg.connect(dsn)
    try:
        status = await project_connection_status(conn)
    finally:
        await conn.close()
    with_repo = {s for s in status.values() if s != "no_repo"}
    # "stale" once the wall clock is more than 14 days past the seed's now
    assert with_repo and with_repo <= {"connected", "connected_stale"}, status


async def test_users_admin_with_marker_and_member(seeded):
    dsn, summary = seeded
    users = await _fetch(dsn, "SELECT id::text AS id, name, is_admin, pulse_seen_prev "
                              "FROM users ORDER BY is_admin DESC")
    assert len(users) == 2
    admin, member = users
    assert admin["is_admin"] and not member["is_admin"]
    assert admin["name"] and admin["id"] == summary.admin_id
    assert NOW - timedelta(days=4) < admin["pulse_seen_prev"] < NOW - timedelta(days=2)
    assert member["id"] == summary.member_id


async def test_exactly_one_secret_linked_into_a_project(seeded):
    dsn, summary = seeded
    secrets_ = await _fetch(dsn, "SELECT id, title FROM nodes WHERE kind='secret'")
    assert len(secrets_) == 1
    assert secrets_[0]["title"] == summary.secret_title
    in_project = await _val(dsn, """
        SELECT count(*) FROM edges e JOIN nodes p ON p.id=e.dst_id AND p.kind='project'
         WHERE e.src_id=$1 AND e.label='part_of' AND e.valid_to IS NULL""",
                            secrets_[0]["id"])
    assert in_project == 1


# ------------------------------------------------------------------ time distribution

async def test_events_spread_over_fourteen_days(seeded):
    dsn, _ = seeded
    assert await _val(dsn, "SELECT count(*) FROM events WHERE created_at > $1", NOW) == 0
    days = await _val(dsn, "SELECT count(DISTINCT date_trunc('day', created_at)) "
                           "FROM events WHERE created_at > $1", WINDOW_START)
    assert days >= 12
    # per top-level project: events of its member nodes inside the window
    rows = await _fetch(dsn, """
        SELECT p.id, count(ev.seq) AS n
          FROM nodes p
          LEFT JOIN edges m ON m.dst_id = p.id AND m.label='part_of' AND m.valid_to IS NULL
          LEFT JOIN events ev ON ev.target='node' AND ev.target_id = m.src_id
                             AND ev.created_at > $1
         WHERE p.kind='project'
         GROUP BY p.id ORDER BY n DESC""", WINDOW_START)
    counts = [r["n"] for r in rows]
    assert counts[0] >= 25                      # some projects are very active
    assert sum(1 for n in counts if 0 < n <= 6) >= 3   # several quiet ones
    assert sum(1 for n in counts if n == 0) >= 3       # some without movement


async def test_projection_matches_a_rebuild_from_the_event_log(pg_dsn):
    """Backdating keeps events, nodes and edges consistent: replaying the event
    log (ops/rebuild.py) reproduces every projection timestamp. Own database —
    the rebuild truncates the projection."""
    dsn, _ = await _seeded_db(pg_dsn)
    node_sql = ("SELECT id, kind, title, status, merged_into, created_at, updated_at, "
                "last_event_seq FROM nodes ORDER BY id")
    edge_sql = ("SELECT id, src_id, dst_id, label, valid_from, valid_to, last_event_seq "
                "FROM edges ORDER BY id")
    live = ([dict(r) for r in await _fetch(dsn, node_sql)],
            [dict(r) for r in await _fetch(dsn, edge_sql)])
    pool = await make_pool(dsn)
    try:
        await rebuild_projection(pool)
    finally:
        await pool.close()
    rebuilt = ([dict(r) for r in await _fetch(dsn, node_sql)],
               [dict(r) for r in await _fetch(dsn, edge_sql)])
    assert live[0] == rebuilt[0]
    assert live[1] == rebuilt[1]


# ---------------------------------------------------------------------- determinism

async def _fingerprint(dsn: str) -> list:
    return [
        [tuple(r) for r in await _fetch(
            dsn, "SELECT id, event_type, target_id, created_at, actor, source, payload "
                 "FROM events ORDER BY seq")],
        [tuple(r) for r in await _fetch(
            dsn, "SELECT id, kind, title, body, properties, status, updated_at "
                 "FROM nodes ORDER BY id")],
        [tuple(r) for r in await _fetch(
            dsn, "SELECT id, src_id, dst_id, label, valid_from, valid_to FROM edges "
                 "ORDER BY id")],
        [tuple(r) for r in await _fetch(
            dsn, "SELECT id, action_type, status, created_at FROM proposals ORDER BY id")],
        [tuple(r) for r in await _fetch(
            dsn, "SELECT delivery_id, project_id, received_at, commits FROM github_pushes "
                 "ORDER BY delivery_id, project_id")],
        [tuple(r) for r in await _fetch(
            dsn, "SELECT id, name, is_admin, pulse_seen_prev FROM users ORDER BY id")],
    ]


async def test_same_seed_same_now_gives_identical_data(seeded, pg_dsn):
    dsn, summary = seeded
    other_dsn, other = await _seeded_db(pg_dsn)
    assert other == summary
    assert await _fingerprint(other_dsn) == await _fingerprint(dsn)


# ------------------------------------------------------------------------ refusals

async def test_refuses_a_database_that_is_not_empty(pool):
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO nodes (id, kind, title, context, last_event_seq) "
            "VALUES ($1, 'concept', 'real data', 'dev', 0)", uuid.uuid4())
    with pytest.raises(DemoTargetRefused, match="not empty"):
        await seed_demo(pool, now=NOW)
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM nodes") == 1


@pytest.mark.parametrize("dsn", [
    "postgresql://ocellio:x@db.internal:5432/ocellio",
    "postgresql://ocellio:x@10.0.0.7/ocellio",
    "postgresql:///ocellio?host=/var/run/postgresql",
    "postgresql://ocellio:x@one.example.test/ocellio",
])
def test_refuses_non_local_hosts(dsn):
    with pytest.raises(DemoTargetRefused, match="local"):
        assert_local_target(dsn)


@pytest.mark.parametrize("dsn", [
    "postgresql://ocellio:x@localhost:5432/ocellio",
    "postgresql://ocellio:x@127.0.0.1:55432/demo",
    "postgresql://ocellio:x@[::1]:5432/demo",
])
def test_accepts_local_hosts(dsn):
    assert_local_target(dsn)


def test_testcontainers_host_only_when_passed_explicitly():
    dsn = "postgresql://ocellio:x@172.17.0.1:32771/ocellio"
    with pytest.raises(DemoTargetRefused):
        assert_local_target(dsn)
    assert_local_target(dsn, extra_hosts={"172.17.0.1"})


def test_cli_requires_the_local_flag(monkeypatch, capsys):
    connected = []
    monkeypatch.setattr(demo_seed, "make_pool", lambda *a, **k: connected.append(a))
    with pytest.raises(SystemExit) as exc:
        demo_seed.main(["--database-url", "postgresql://ocellio:x@localhost/ocellio"])
    assert exc.value.code != 0
    assert "--i-know-this-is-local" in capsys.readouterr().err
    assert connected == []


def test_cli_refuses_a_remote_host_before_connecting(monkeypatch, capsys):
    connected = []
    monkeypatch.setattr(demo_seed, "make_pool", lambda *a, **k: connected.append(a))
    with pytest.raises(SystemExit) as exc:
        demo_seed.main(["--database-url", "postgresql://ocellio:x@db.internal/ocellio",
                        "--i-know-this-is-local"])
    assert exc.value.code != 0
    assert "local" in capsys.readouterr().err
    assert connected == []
