"""github_app part 2: push rows, project status (the seven states of the spec),
repo overview, set_project_repo (event-sourced), commit_counts.

Own SQL helpers instead of tests/web/conftest fixtures (those are package-local)."""
from __future__ import annotations

import json

import pytest
from cryptography.fernet import Fernet
from uuid_extensions import uuid7

from ocellio.domain.errors import VersionConflict
from ocellio.ingest.adapters.github import PushMeta
from ocellio.integrations import github_app as ga
from ocellio.settings import settings


@pytest.fixture(autouse=True)
def _enc_key(monkeypatch):
    monkeypatch.setattr(settings, "webhook_enc_key", Fernet.generate_key().decode())


def _as_list(val) -> list:
    return val if isinstance(val, list) else json.loads(val or "[]")


async def _project(conn, *, repo: str | None = None, title: str = "P") -> str:
    pid = str(uuid7())
    props = json.dumps({"github_repo": repo} if repo else {})
    await conn.execute(
        "INSERT INTO nodes (id, kind, title, body, properties, context, status, last_event_seq)"
        " VALUES ($1::uuid,'project',$2,'',$3::jsonb,'dev','active',0)", pid, title, props)
    return pid


async def _node(conn, *, kind: str, status: str = "active") -> str:
    nid = str(uuid7())
    await conn.execute(
        "INSERT INTO nodes (id, kind, title, body, properties, context, status, last_event_seq)"
        " VALUES ($1::uuid,$2,'n','','{}'::jsonb,'dev',$3,0)", nid, kind, status)
    return nid


async def _edge(conn, src: str, dst: str, label: str) -> str:
    eid = str(uuid7())
    await conn.execute(
        "INSERT INTO edges (id, src_id, dst_id, label, properties, context, source, last_event_seq)"
        " VALUES ($1::uuid,$2::uuid,$3::uuid,$4,'{}'::jsonb,'dev','test',0)",
        eid, src, dst, label)
    return eid


async def _app(conn) -> None:
    await ga.store_app(conn, app_id=4711, slug="ocellio", name="ocellio",
                       html_url="https://github.com/apps/ocellio", owner_login="owner",
                       webhook_secret="s3cret", created_by=None)


async def _install(conn, installation_id: int, login: str, selection: str = "all",
                   *, suspended: bool = False, deleted: bool = False) -> None:
    await conn.execute(
        """INSERT INTO github_installations
             (installation_id, account_login, account_type, repository_selection,
              suspended_at, deleted_at)
           VALUES ($1, $2, 'Organization', $3,
                   CASE WHEN $4::boolean THEN now() END,
                   CASE WHEN $5::boolean THEN now() END)""",
        installation_id, login, selection, suspended, deleted)


async def _repo(conn, full_name: str, installation_id: int) -> None:
    await conn.execute(
        "INSERT INTO github_repos (full_name, installation_id) VALUES ($1, $2)",
        full_name, installation_id)


def _meta(repo: str = "acme-org/ocellio", branch: str = "main", *,
          forced: bool = False) -> PushMeta:
    return PushMeta(repo=repo, ref=f"refs/heads/{branch}", branch=branch,
                    is_default_branch=(branch == "main"), before="a" * 40, after="b" * 40,
                    compare=f"https://github.com/{repo}/compare/aaa...bbb", forced=forced,
                    deleted=False, pusher="owner", installation_id=1)


def _commits(n: int) -> list[dict]:
    return [{"sha": f"{i:040x}", "short_sha": f"{i:012x}", "title": f"feat: c{i}",
             "url": f"https://github.com/acme-org/ocellio/commit/{i:040x}",
             "author": "owner", "at": "2026-09-10T10:00:00Z", "refs": []}
            for i in range(n)]


# --- Labels ------------------------------------------------------------------

def test_status_label_covers_all_statuses_and_repo_label_is_english():
    assert set(ga.STATUSES) <= set(ga.STATUS_LABEL)
    assert ga.STATUS_LABEL["connected"] == "GitHub ✓"
    assert ga.STATUS_LABEL["app_missing"] == "GitHub app missing"
    # "unassigned" is NOT a project status, only the repo state of the
    # admin overview — own constant instead of an entry in STATUS_LABEL.
    assert "unassigned" not in ga.STATUS_LABEL
    assert ga.REPO_UNASSIGNED_LABEL == "No project assigned"


# --- record_push ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_record_push_caps_commits_at_50_but_counts_all(pool):
    async with pool.acquire() as conn:
        pid = await _project(conn, repo="acme-org/ocellio")
        ok = await ga.record_push(conn, delivery_id="d1", project_id=pid,
                                  meta=_meta(), commits=_commits(60))
        row = await conn.fetchrow(
            "SELECT project_id, repo, ref, branch, is_default_branch, before_sha, after_sha,"
            " compare_url, pusher, forced, commit_count, commits"
            " FROM github_pushes WHERE delivery_id='d1'")
    assert ok is True
    assert str(row["project_id"]) == pid
    assert row["commit_count"] == 60
    assert len(_as_list(row["commits"])) == ga.MAX_COMMITS == 50
    # Capping happens at the start: the head commit (last of the delivery) stays.
    assert _as_list(row["commits"])[0]["title"] == "feat: c10"
    assert _as_list(row["commits"])[-1]["title"] == "feat: c59"
    assert (row["repo"], row["ref"], row["branch"]) == (
        "acme-org/ocellio", "refs/heads/main", "main")
    assert row["is_default_branch"] is True and row["forced"] is False
    assert (row["before_sha"], row["after_sha"]) == ("a" * 40, "b" * 40)
    assert row["compare_url"].startswith("https://github.com/acme-org/ocellio/compare/")
    assert row["pusher"] == "owner"


@pytest.mark.asyncio
async def test_record_push_duplicate_delivery_is_noop_also_for_unassigned(pool):
    async with pool.acquire() as conn:
        pid = await _project(conn, repo="acme-org/ocellio")
        first = await ga.record_push(conn, delivery_id="d1", project_id=pid,
                                     meta=_meta(), commits=_commits(1))
        again = await ga.record_push(conn, delivery_id="d1", project_id=pid,
                                     meta=_meta(), commits=_commits(1))
        # NULLS NOT DISTINCT: two unassigned rows of the same delivery are a duplicate
        u1 = await ga.record_push(conn, delivery_id="d2", project_id=None,
                                  meta=_meta(), commits=_commits(1))
        u2 = await ga.record_push(conn, delivery_id="d2", project_id=None,
                                  meta=_meta(), commits=_commits(1))
        n = await conn.fetchval("SELECT count(*) FROM github_pushes")
    assert (first, again, u1, u2) == (True, False, True, False)
    assert n == 2


@pytest.mark.asyncio
async def test_record_push_sweeps_unassigned_rows_older_than_7_days(pool):
    async with pool.acquire() as conn:
        pid = await _project(conn, repo="acme-org/ocellio")
        await ga.record_push(conn, delivery_id="old-unassigned", project_id=None,
                             meta=_meta(), commits=_commits(1))
        await ga.record_push(conn, delivery_id="old-assigned", project_id=pid,
                             meta=_meta(), commits=_commits(1))
        await conn.execute(
            "UPDATE github_pushes SET received_at = now() - interval '8 days'"
            " WHERE delivery_id IN ('old-unassigned', 'old-assigned')")
        await ga.record_push(conn, delivery_id="fresh-unassigned", project_id=None,
                             meta=_meta(), commits=_commits(1))
        ids = {r["delivery_id"] for r in await conn.fetch(
            "SELECT delivery_id FROM github_pushes")}
    # assigned rows stay unlimited (spec §10), unassigned > 7 days are dropped
    assert ids == {"old-assigned", "fresh-unassigned"}


# --- unassigned / assign -----------------------------------------------------------

@pytest.mark.asyncio
async def test_unassigned_pushes_grouped_by_repo_and_assign_moves_rows(pool):
    async with pool.acquire() as conn:
        await ga.record_push(conn, delivery_id="u1", project_id=None,
                             meta=_meta(branch="main"), commits=_commits(2))
        await ga.record_push(conn, delivery_id="u2", project_id=None,
                             meta=_meta(branch="feat/x"), commits=_commits(1))
        await ga.record_push(conn, delivery_id="u3", project_id=None,
                             meta=_meta(repo="umbrella-org/api"), commits=_commits(1))
        rows = await ga.unassigned_pushes(conn)
        by = {r["repo"]: r for r in rows}
        assert set(by) == {"acme-org/ocellio", "umbrella-org/api"}
        assert by["acme-org/ocellio"]["count"] == 2
        assert by["acme-org/ocellio"]["branches"] == ["feat/x", "main"]
        assert by["acme-org/ocellio"]["last_at"] is not None
        assert by["umbrella-org/api"]["count"] == 1

        # Window: older than `days` drops out, a larger window shows it again
        await conn.execute(
            "UPDATE github_pushes SET received_at = now() - interval '9 days'"
            " WHERE delivery_id='u3'")
        assert [r["repo"] for r in await ga.unassigned_pushes(conn)] == ["acme-org/ocellio"]
        assert len(await ga.unassigned_pushes(conn, days=30)) == 2

        pid = await _project(conn, repo="acme-org/ocellio")
        moved = await ga.assign_unassigned_pushes(conn, repo="Acme-Org/Ocellio", project_id=pid)
        moved_again = await ga.assign_unassigned_pushes(conn, repo="acme-org/ocellio",
                                                        project_id=pid)
        assigned = await conn.fetchval(
            "SELECT count(*) FROM github_pushes WHERE project_id=$1::uuid", pid)
        left = await ga.unassigned_pushes(conn, days=30)
    assert (moved, moved_again, assigned) == (2, 0, 2)
    assert [r["repo"] for r in left] == ["umbrella-org/api"]


# --- latest_push / recent_pushes -----------------------------------------------------

@pytest.mark.asyncio
async def test_latest_push_returns_newest_row_with_head_commit_title(pool):
    async with pool.acquire() as conn:
        pid = await _project(conn, repo="acme-org/ocellio")
        assert await ga.latest_push(conn, pid) is None
        await ga.record_push(conn, delivery_id="p1", project_id=pid,
                             meta=_meta(), commits=_commits(3))
        await conn.execute(
            "UPDATE github_pushes SET received_at = now() - interval '1 hour'"
            " WHERE delivery_id='p1'")
        # GitHub's delivery order: oldest commit first, head last
        head = [{"sha": "d" * 40, "short_sha": "d" * 12, "title": "fix: second", "url": "u",
                 "author": "owner", "at": "2026-09-10T11:00:00Z", "refs": []},
                {"sha": "c" * 40, "short_sha": "c" * 12, "title": "fix: head", "url": "u",
                 "author": "owner", "at": "2026-09-10T11:01:00Z", "refs": []}]
        await ga.record_push(conn, delivery_id="p2", project_id=pid,
                             meta=_meta(branch="feat/y", forced=True), commits=head)
        lp = await ga.latest_push(conn, pid)
    assert set(lp) == {"received_at", "branch", "commit_count", "head_title",
                       "compare_url", "forced"}
    assert (lp["branch"], lp["commit_count"], lp["forced"]) == ("feat/y", 2, True)
    assert lp["head_title"] == "fix: head"
    assert lp["compare_url"].startswith("https://github.com/acme-org/ocellio/compare/")
    assert lp["received_at"] is not None


@pytest.mark.asyncio
async def test_recent_pushes_only_assigned_rows_within_window(pool):
    async with pool.acquire() as conn:
        pid = await _project(conn, repo="acme-org/ocellio")
        await ga.record_push(conn, delivery_id="r1", project_id=pid,
                             meta=_meta(), commits=_commits(2))
        await ga.record_push(conn, delivery_id="r2", project_id=None,
                             meta=_meta(), commits=_commits(1))
        await ga.record_push(conn, delivery_id="r3", project_id=pid,
                             meta=_meta(), commits=_commits(1))
        await conn.execute(
            "UPDATE github_pushes SET received_at = now() - interval '10 days'"
            " WHERE delivery_id='r3'")
        rows = await ga.recent_pushes(conn, days=7)
        rows30 = await ga.recent_pushes(conn, days=30)
    assert [r["delivery_id"] for r in rows] == ["r1"]
    assert [r["delivery_id"] for r in rows30] == ["r1", "r3"]  # received_at desc
    r = rows[0]
    assert r["project_id"] == pid and isinstance(r["id"], int)
    assert isinstance(r["commits"], list) and len(r["commits"]) == 2
    assert r["commits"][1]["title"] == "feat: c1"
    assert {"repo", "ref", "branch", "is_default_branch", "before_sha", "after_sha",
            "compare_url", "pusher", "forced", "commit_count", "received_at"} <= set(r)


# --- commit_counts ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_commit_counts_active_commit_nodes_with_live_part_of_edge(pool):
    async with pool.acquire() as conn:
        pid = await _project(conn, repo="acme-org/ocellio")
        other = await _project(conn)
        c1 = await _node(conn, kind="commit")
        c2 = await _node(conn, kind="commit")
        c_archived = await _node(conn, kind="commit", status="archived")
        c_invalid = await _node(conn, kind="commit")
        task = await _node(conn, kind="task")
        await _edge(conn, c1, pid, "part_of")
        await _edge(conn, c2, pid, "part_of")
        await _edge(conn, c2, task, "implements")          # no part_of → does not count twice
        await _edge(conn, c_archived, pid, "part_of")      # archived node does not count
        eid = await _edge(conn, c_invalid, pid, "part_of")
        await conn.execute("UPDATE edges SET valid_to = now() WHERE id=$1::uuid", eid)
        await _edge(conn, task, pid, "part_of")            # no commit → does not count
        counts = await ga.commit_counts(conn)
    assert counts == {pid: 2}
    assert other not in counts


# --- project_connection_status ----------------------------------------------------

@pytest.mark.asyncio
async def test_status_seven_states_with_app(pool):
    async with pool.acquire() as conn:
        await _app(conn)
        await _install(conn, 1, "acme-org", "all")
        await _install(conn, 2, "umbrella-org", "selected")
        await _repo(conn, "umbrella-org/api", 2)
        await _install(conn, 3, "initech", "all", suspended=True)
        await _install(conn, 4, "globex", "all", deleted=True)
        p_no_repo = await _project(conn)
        p_not_installed = await _project(conn, repo="hooli-io/x")
        p_suspended = await _project(conn, repo="initech/y")
        p_deleted = await _project(conn, repo="globex/z")
        p_not_selected = await _project(conn, repo="umbrella-org/web")
        p_no_push = await _project(conn, repo="acme-org/ocellio")
        p_connected = await _project(conn, repo="https://github.com/Acme-Org/moshi.git")
        p_stale = await _project(conn, repo="umbrella-org/api")
        await ga.record_push(conn, delivery_id="c", project_id=p_connected,
                             meta=_meta(repo="acme-org/moshi"), commits=_commits(1))
        await ga.record_push(conn, delivery_id="s", project_id=p_stale,
                             meta=_meta(repo="umbrella-org/api"), commits=_commits(1))
        await conn.execute(
            "UPDATE github_pushes SET received_at = now() - interval '30 days'"
            " WHERE delivery_id='s'")
        st = await ga.project_connection_status(conn)
    assert st[p_no_repo] == "no_repo"
    assert st[p_not_installed] == "not_installed"
    assert st[p_suspended] == "not_installed"          # suspended installation does not count
    assert st[p_deleted] == "not_installed"            # deleted installation does not count
    assert st[p_not_selected] == "repo_not_selected"   # selection='selected', repo missing
    assert st[p_no_push] == "installed_no_push"        # selection='all' → repo row unnecessary
    assert st[p_connected] == "connected"              # URL/.git/case normalized
    assert st[p_stale] == "connected_stale"            # older than webhook_stale_days (14)
    assert set(st.values()) <= set(ga.STATUSES)
    assert len(st) == 8


@pytest.mark.asyncio
async def test_status_without_app_is_app_missing_or_no_repo(pool):
    """Without a github_app row the status hangs on the repo property alone."""
    async with pool.acquire() as conn:
        p_missing = await _project(conn, repo="acme-org/ocellio")
        p_none = await _project(conn)
        st = await ga.project_connection_status(conn)
    assert st[p_missing] == "app_missing"
    assert st[p_none] == "no_repo"


@pytest.mark.asyncio
async def test_status_app_missing_becomes_not_installed_once_app_exists(pool):
    """app_missing is a state of its own, not a fall-through: without an app a
    project with a repo reports app_missing (badge → /integrations/github), only WITH an app
    does it flip to not_installed (badge → install_url)."""
    async with pool.acquire() as conn:
        p = await _project(conn, repo="acme-org/ocellio")
        before = await ga.project_connection_status(conn)
        await _app(conn)
        after = await ga.project_connection_status(conn)
    assert before[p] == "app_missing"
    assert after[p] == "not_installed"


# --- project_repos_overview -----------------------------------------------------------

@pytest.mark.asyncio
async def test_overview_unions_installed_and_project_repos_with_multi_flag(pool):
    async with pool.acquire() as conn:
        await _app(conn)
        await _install(conn, 1, "acme-org", "all")
        await _repo(conn, "acme-org/ocellio", 1)
        await _repo(conn, "acme-org/orphan", 1)
        await _repo(conn, "acme-org/gone", 1)
        await conn.execute(
            "UPDATE github_repos SET removed_at = now() WHERE full_name='acme-org/gone'")
        p1 = await _project(conn, repo="acme-org/ocellio", title="A")
        p2 = await _project(conn, repo="Acme-Org/ocellio", title="B")   # case → the same repo
        p3 = await _project(conn, repo="hooli-io/only-in-project", title="C")
        await _project(conn, title="ohne Repo")
        await ga.record_push(conn, delivery_id="o", project_id=p1,
                             meta=_meta(), commits=_commits(1))
        rows = await ga.project_repos_overview(conn)
    by = {r["repo"].lower(): r for r in rows}
    assert set(by) == {"acme-org/ocellio", "acme-org/orphan", "hooli-io/only-in-project"}
    assert [r["repo"].lower() for r in rows] == sorted(by)
    oc = by["acme-org/ocellio"]
    assert oc["multi"] is True
    assert (oc["project_id"], oc["project_title"]) == (p1, "A")   # first project by title
    assert oc["project_id"] != p2                                # B is only the second claimant
    assert oc["status"] == "connected"
    assert oc["last_push_at"] is not None       # from github_pushes, github_repos.last_push_at NULL
    assert by["acme-org/orphan"] == {
        "repo": "acme-org/orphan", "project_id": None, "project_title": None,
        "status": "unassigned", "last_push_at": None, "multi": False}
    only = by["hooli-io/only-in-project"]
    assert (only["project_id"], only["status"], only["multi"]) == (p3, "not_installed", False)


# --- set_project_repo -------------------------------------------------------------

@pytest.mark.asyncio
async def test_set_project_repo_writes_node_updated_event_with_actor(pool):
    async with pool.acquire() as conn:
        pid = await _project(conn)
    ok = await ga.set_project_repo(pool, pid, "https://github.com/acme-org/ocellio.git",
                                   actor="agent:laptop")
    assert ok is True
    async with pool.acquire() as conn:
        node = await conn.fetchrow(
            "SELECT version, updated_by, properties::text AS props FROM nodes"
            " WHERE id=$1::uuid", pid)
        ev = await conn.fetchrow(
            "SELECT event_type, target, actor, source, payload::text AS payload FROM events"
            " WHERE target_id=$1::uuid ORDER BY seq DESC LIMIT 1", pid)
        n_events = await conn.fetchval(
            "SELECT count(*) FROM events WHERE target_id=$1::uuid", pid)
    assert json.loads(node["props"])["github_repo"] == "acme-org/ocellio"   # normalized
    assert node["version"] == 2 and node["updated_by"] == "agent:laptop"
    assert (ev["event_type"], ev["target"], ev["actor"]) == ("node_updated", "node", "agent:laptop")
    payload = json.loads(ev["payload"])
    assert payload["patch"]["properties"]["github_repo"] == "acme-org/ocellio"
    assert payload["pre_image"]["properties"] == {}
    assert n_events == 1


@pytest.mark.asyncio
async def test_set_project_repo_idempotent_none_removes_key_and_failures_return_false(pool):
    async with pool.acquire() as conn:
        pid = await _project(conn, repo="acme-org/ocellio")
        await conn.execute(
            "UPDATE nodes SET properties = properties || '{\"lang\": \"py\"}'::jsonb"
            " WHERE id=$1::uuid", pid)

    async def _events() -> int:
        async with pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT count(*) FROM events WHERE target_id=$1::uuid", pid)

    async def _props() -> dict:
        async with pool.acquire() as conn:
            return json.loads(await conn.fetchval(
                "SELECT properties::text FROM nodes WHERE id=$1::uuid", pid))

    # same repo (also spelled differently) → no-op, no event
    assert await ga.set_project_repo(pool, pid, "acme-org/ocellio", actor="agent:laptop") is True
    assert await ga.set_project_repo(pool, pid, "github.com/acme-org/ocellio",
                                     actor="agent:laptop") is True
    assert await _events() == 0
    # None only removes the key, other properties stay
    assert await ga.set_project_repo(pool, pid, None, actor="admin:owner") is True
    assert await _props() == {"lang": "py"}
    assert await _events() == 1
    # None without a key → no-op
    assert await ga.set_project_repo(pool, pid, None, actor="admin:owner") is True
    assert await _events() == 1
    # Error cases: unknown project, no UUID, unparsable repo, non-project
    # → False, no event
    assert await ga.set_project_repo(pool, str(uuid7()), "x/y", actor="a") is False
    assert await ga.set_project_repo(pool, "not-a-uuid", "x/y", actor="a") is False
    assert await ga.set_project_repo(pool, pid, "garbage", actor="a") is False
    async with pool.acquire() as conn:
        task = await _node(conn, kind="task")
    assert await ga.set_project_repo(pool, task, "x/y", actor="a") is False
    assert await _events() == 1


@pytest.mark.asyncio
async def test_set_project_repo_returns_false_on_version_conflict(pool, monkeypatch):
    """T4-3: domain errors of the write are caught (False, no event);
    everything else propagates (no bare except)."""
    async with pool.acquire() as conn:
        pid = await _project(conn)

    async def _conflict(*_args, **_kwargs):
        raise VersionConflict(pid, 7, 1)

    monkeypatch.setattr("ocellio.core.nodes.update_node", _conflict)
    assert await ga.set_project_repo(pool, pid, "a/b", actor="x") is False
    async with pool.acquire() as conn:
        n_events = await conn.fetchval(
            "SELECT count(*) FROM events WHERE target_id=$1::uuid", pid)
        repo = await conn.fetchval(
            "SELECT properties->>'github_repo' FROM nodes WHERE id=$1::uuid", pid)
    assert (n_events, repo) == (0, None)
