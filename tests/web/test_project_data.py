"""S5-B: project_rows — freshness, connection status, what-last row, orphan row.
Task 8 (GitHub App): badge table, push status line, status mapping via the
github_app provider (mocked), commit counter + commit group removed."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from ocellio.integrations import github_app
from ocellio.web.project_data import (
    board_columns,
    conn_badge,
    prio_rank,
    project_detail,
    project_rows,
    push_line,
    task_state,
)


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_project_rows_enriches_freshness_href_and_last_line(
        pool, seed_node, seed_edge, seed_event, seed_user):
    uid = await seed_user()
    proj = await seed_node(kind="project", title="Alpha")
    doc = await seed_node(kind="document", title="Doku X")
    await seed_edge(doc, proj, label="part_of")
    await seed_event(doc, event_type="node_created", actor=str(uid))
    async with pool.acquire() as conn:
        rows = await project_rows(conn)
    r = next(r for r in rows if r["name"] == "Alpha")
    assert r["freshness"] == "fresh"
    assert r["href"] == f"/projects/{proj}"
    assert r["conn_status"] == "no_repo"
    assert "legte 1 Entität an" in r["last_line"]
    assert "Doku X" in r["last_line"] and "Human" in r["last_line"]


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_project_rows_orphan_row_and_no_activity(pool, seed_node):
    await seed_node(kind="concept", title="Lose Notiz")   # no part_of
    await seed_node(kind="project", title="Still")  # project without events
    async with pool.acquire() as conn:
        rows = await project_rows(conn)
    orphan = next(r for r in rows if r["id"] is None)
    assert orphan["href"] == "/entities" and orphan["name"] == "Ohne Projekt"
    still = next(r for r in rows if r["name"] == "Still")
    assert still["last_line"] is None


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_project_detail_board_cols_and_summary(pool, seed_node, seed_edge):
    proj = await seed_node(kind="project", title="Alpha", body="# Beschreibung\nKern.")
    doc = await seed_node(kind="document", title="Doku")
    t1 = await seed_node(kind="task", title="Bau X")
    t2 = await seed_node(kind="task", title="Klemmt")
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE nodes SET properties = "
            "'{\"status\":\"open\",\"priority\":\"P2\",\"effort\":\"S\",\"category\":\"bug\"}'::jsonb "
            "WHERE id = $1::uuid", t1)
        await conn.execute(
            "UPDATE nodes SET properties = "
            "'{\"status\":\"blocked\",\"priority\":\"P1\",\"reopen_count\":1}'::jsonb "
            "WHERE id = $1::uuid", t2)
    await seed_edge(doc, proj, label="part_of")
    await seed_edge(t1, proj, label="part_of")
    await seed_edge(t2, proj, label="part_of")
    async with pool.acquire() as conn:
        d = await project_detail(conn, proj)
    assert d["title"] == "Alpha" and "Beschreibung" in d["body"]
    assert [g["kind"] for g in d["kind_groups"]] == ["document"]
    assert "tasks" not in d and "board" not in d
    # S5-G: column shape for the board page + summary fields for the detail page.
    assert [c["state"] for c in d["board_cols"]] == ["blocked", "in_progress", "open", "done"]
    blocked = d["board_cols"][0]["entries"][0]
    assert blocked["reopen_count"] == 1 and blocked["priority"] == "P1"
    assert "status" not in blocked
    assert d["task_total"] == 2
    assert d["task_line"] == "1 blockiert · 1 offen"
    assert [s["state"] for s in d["task_segbar"]] == ["blocked", "open"]
    assert d["entity_count"] == 3


@pytest.mark.asyncio
async def test_project_detail_none_for_missing_or_nonproject(pool, seed_node):
    doc = await seed_node(kind="document", title="Kein Projekt")
    async with pool.acquire() as conn:
        assert await project_detail(conn, doc) is None
        assert await project_detail(conn, "00000000-0000-0000-0000-000000000000") is None


def test_task_state_precedence_and_mapping():
    assert task_state({"status": "in_progress", "bucket": "done"}) == "in_progress"
    assert task_state({"status_label": "open"}) == "open"
    assert task_state({"task_status": "open"}) == "open"
    assert task_state({"bucket": "doing"}) == "in_progress"
    assert task_state({"bucket": "backlog"}) == "open"
    assert task_state({"bucket": "waiting"}) == "open"
    assert task_state({"bucket": "done"}) == "done"
    assert task_state({"status": "backlog"}) is None   # unknown value: no fall-through
    assert task_state({"bucket": "irgendwas"}) is None
    assert task_state({}) is None
    # F1: free-form agent JSON can also deliver lists/dicts — not hashable,
    # must end up as "unknown" instead of raising TypeError.
    assert task_state({"bucket": ["x"]}) is None
    assert task_state({"status": ["open"]}) is None   # set, but not a str: no fall-through


def test_prio_rank_merges_both_vocabularies():
    assert prio_rank({"priority": "P1"}) == prio_rank({"priority": "urgent"}) == 0
    assert prio_rank({"priority": "P2"}) == prio_rank({"priority": "high"}) == 1
    assert prio_rank({"priority": "P3"}) == prio_rank({"priority": "medium"}) == 2
    assert prio_rank({"priority": "low"}) == 3
    assert prio_rank({}) == 4
    assert prio_rank({"priority": ["P1"]}) == 4  # F1: non-str value → rank 4 (unset)


@pytest.mark.german_ui
def test_board_columns_fixed_active_plus_conditional():
    """S5-G board page: the four active columns ALWAYS appear (an empty column
    = visible structure); Done/No status only if populated."""
    tasks = [
        {"id": "1", "title": "a", "state": "open", "prio_rank": 2},
        {"id": "2", "title": "b", "state": "blocked", "prio_rank": 0},
        {"id": "3", "title": "c", "state": "open", "prio_rank": 0},
        {"id": "4", "title": "d", "state": None, "prio_rank": 4},
    ]
    cols = board_columns(tasks)
    assert [c["state"] for c in cols] == ["blocked", "in_progress", "open", "done", "none"]
    assert [c["count"] for c in cols] == [1, 0, 2, 0, 1]
    open_col = cols[2]
    assert open_col["label"] == "Offen" and open_col["entries"][0]["id"] == "3"


def test_board_columns_closed_only_when_present():
    cols = board_columns([{"id": "1", "title": "x", "state": "closed", "prio_rank": 4}])
    assert [c["state"] for c in cols] == ["blocked", "in_progress", "open", "done", "closed"]
    assert cols[4]["count"] == 1
    cols_empty = board_columns([])
    assert [c["state"] for c in cols_empty] == ["blocked", "in_progress", "open", "done"]


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_project_rows_task_segbar_und_zeile(pool, seed_node, seed_edge):
    proj = await seed_node(kind="project", title="Alpha")
    t1 = await seed_node(kind="task", title="A")
    t2 = await seed_node(kind="task", title="B")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET properties = '{\"status\":\"open\"}'::jsonb "
                           "WHERE id = $1::uuid", t1)
        await conn.execute("UPDATE nodes SET properties = '{\"status\":\"blocked\"}'::jsonb "
                           "WHERE id = $1::uuid", t2)
    await seed_edge(t1, proj, label="part_of")
    await seed_edge(t2, proj, label="part_of")
    async with pool.acquire() as conn:
        rows = await project_rows(conn)
    r = next(r for r in rows if r["name"] == "Alpha")
    assert r["task_line"] == "1 blockiert · 1 offen"
    assert [s["state"] for s in r["task_segbar"]] == ["blocked", "open"]
    assert all(s["w_class"].startswith("w-") for s in r["task_segbar"])


@pytest.mark.asyncio
async def test_project_rows_nur_closed_keine_taskzeile(pool, seed_node, seed_edge):
    proj = await seed_node(kind="project", title="Ruhig")
    t = await seed_node(kind="task", title="Alt")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET properties = '{\"status\":\"closed\"}'::jsonb "
                           "WHERE id = $1::uuid", t)
    await seed_edge(t, proj, label="part_of")
    async with pool.acquire() as conn:
        rows = await project_rows(conn)
    r = next(r for r in rows if r["name"] == "Ruhig")
    assert r["task_line"] is None and r["task_segbar"] is None


# ---- Task 8: Badge-Tabelle (Kontrakt project_data) --------------------------

def test_conn_badge_table_texts_and_targets():
    assert conn_badge("no_repo") is None
    assert conn_badge("app_missing") == {
        "text": "GitHub app missing", "href": "/integrations/github", "external": False}
    assert conn_badge("not_installed", owner="acme-org",
                      install_url="https://github.com/apps/ocellio/installations/new") == {
        "text": "Install the GitHub app for acme-org",
        "href": "https://github.com/apps/ocellio/installations/new", "external": True}
    # Without an owner (unparsable repo) no "for None"; without an app no link.
    assert conn_badge("not_installed") == {
        "text": "Install the GitHub app", "href": None, "external": True}
    assert conn_badge("repo_not_selected") == {
        "text": "Allow the repo on GitHub",
        "href": "https://github.com/settings/installations", "external": True}
    assert conn_badge("installed_no_push")["text"] == "GitHub ✓ · waiting for the first push"
    assert conn_badge("connected") == {"text": "GitHub ✓", "href": None, "external": False}
    assert conn_badge("connected_stale", stale_days=30)["text"] == "GitHub ⚠ quiet for 30 days"
    assert conn_badge("connected_stale", stale_days=1)["text"] == "GitHub ⚠ quiet for 1 day"
    for s in ("installed_no_push", "connected_stale"):
        assert conn_badge(s, stale_days=3)["href"] is None


def test_conn_badge_texts_in_german():
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    try:
        assert conn_badge("app_missing")["text"] == "GitHub-App fehlt"
        assert conn_badge("not_installed", owner="acme-org")["text"] == \
            "GitHub-App für acme-org installieren"
        assert conn_badge("connected_stale", stale_days=1)["text"] == "GitHub ⚠ seit 1 Tag still"
        assert conn_badge("connected_stale", stale_days=30)["text"] == \
            "GitHub ⚠ seit 30 Tagen still"
    finally:
        i18n._current.reset(token)


def test_conn_badge_stale_without_days_falls_back_to_setting(monkeypatch):
    from ocellio.settings import settings
    monkeypatch.setattr(settings, "webhook_stale_days", 14)
    assert conn_badge("connected_stale")["text"] == "GitHub ⚠ quiet for 14 days"


def test_conn_badge_unknown_status_is_generic_warning():
    assert conn_badge("irgendwas") == {"text": "GitHub ⚠", "href": None, "external": False}


@pytest.mark.german_ui
def test_push_line_german_singular_plural_and_force():
    now = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)
    lp = {"received_at": now - timedelta(minutes=3), "branch": "main", "commit_count": 3,
          "head_title": "feat: Login", "compare_url": "https://github.com/e/r/compare/a...b",
          "forced": False}
    assert push_line(lp, now) == "Letzter Push vor 3 Min · main · 3 Commits"
    assert push_line({**lp, "commit_count": 1, "received_at": now}, now) == \
        "Letzter Push gerade eben · main · 1 Commit"
    assert push_line({**lp, "forced": True}, now).endswith("· 3 Commits · force-push")


# ---- Task 8: Status-Provider github_app (gemockt) ---------------------------

def _fake_status(mapping: dict[str, str]):
    async def _f(conn):
        return mapping
    return _f


async def _fake_app(conn):
    return {"app_id": 4711, "slug": "ocellio", "name": "ocellio",
            "html_url": "https://github.com/apps/ocellio", "owner_login": "owner",
            "ping_received_at": None, "created_at": None,
            "install_url": "https://github.com/apps/ocellio/installations/new",
            "secret_ok": True}


async def _no_app(conn):
    return None


def _fake_latest_push(days_ago: int, commit_count: int = 3):
    """The extra hour is deliberate: project_detail/project_rows read `now` from the DB BEFORE
    the latest_push call. Without it the distance would lie just below
    days_ago and _stale_days (full days, floor) would yield 29 instead of 30."""
    async def _f(conn, project_id):
        return {"received_at": datetime.now(timezone.utc) - timedelta(days=days_ago,
                                                                     hours=1),
                "branch": "main", "commit_count": commit_count, "head_title": "feat: Login",
                "compare_url": "https://github.com/acme-org/ocellio/compare/a...b",
                "forced": False}
    return _f


async def _set_repo(pool, proj: str, repo: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE nodes SET properties = jsonb_build_object('github_repo', $2::text) "
            "WHERE id = $1::uuid", proj, repo)


@pytest.mark.asyncio
async def test_project_detail_not_installed_maps_label_install_url_badge(
        pool, seed_node, monkeypatch):
    proj = await seed_node(kind="project", title="Alpha")
    await _set_repo(pool, proj, "https://github.com/acme-org/ocellio.git")
    monkeypatch.setattr(github_app, "project_connection_status",
                        _fake_status({proj: "not_installed"}))
    monkeypatch.setattr(github_app, "get_app", _fake_app)
    async with pool.acquire() as conn:
        d = await project_detail(conn, proj)
    assert d["conn_status"] == "not_installed"
    assert d["conn_label"] == github_app.STATUS_LABEL["not_installed"]
    assert d["install_url"] == "https://github.com/apps/ocellio/installations/new"
    assert d["conn_badge"] == {"text": "Install the GitHub app for acme-org",
                               "href": d["install_url"], "external": True}
    assert d["latest_push"] is None and d["commit_count"] == 0
    assert d["github_repo"] == "https://github.com/acme-org/ocellio.git"  # raw value stays


@pytest.mark.asyncio
async def test_project_detail_app_missing_links_integrations_page(
        pool, seed_node, monkeypatch):
    proj = await seed_node(kind="project", title="Alpha")
    await _set_repo(pool, proj, "acme-org/ocellio")
    monkeypatch.setattr(github_app, "project_connection_status",
                        _fake_status({proj: "app_missing"}))
    monkeypatch.setattr(github_app, "get_app", _no_app)
    async with pool.acquire() as conn:
        d = await project_detail(conn, proj)
    assert d["install_url"] == "/integrations/github"
    assert d["conn_badge"]["href"] == "/integrations/github"
    assert d["conn_badge"]["text"] == "GitHub app missing"


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_project_detail_connected_has_no_install_url(pool, seed_node, monkeypatch):
    proj = await seed_node(kind="project", title="Alpha")
    await _set_repo(pool, proj, "acme-org/ocellio")
    monkeypatch.setattr(github_app, "project_connection_status",
                        _fake_status({proj: "connected"}))
    monkeypatch.setattr(github_app, "get_app", _fake_app)
    monkeypatch.setattr(github_app, "latest_push", _fake_latest_push(0))
    async with pool.acquire() as conn:
        d = await project_detail(conn, proj)
    assert d["install_url"] is None
    assert d["conn_badge"] == {"text": "GitHub ✓", "href": None, "external": False}
    # The relative time is not pinned here: `now` comes from the DB and is read BEFORE
    # the mocked latest_push (hour offset, see _fake_latest_push)
    # — the seconds drift across the 60-minute boundary. The exact text is pinned by
    # test_push_line_german_singular_plural_and_force with a fixed `now`.
    assert d["latest_push"]["line"].startswith("Letzter Push vor ")
    assert d["latest_push"]["line"].endswith(" · main · 3 Commits")
    assert d["latest_push"]["head_title"] == "feat: Login"
    assert d["latest_push"]["compare_url"].startswith("https://github.com/")


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_project_detail_stale_days_from_latest_push(pool, seed_node, monkeypatch):
    proj = await seed_node(kind="project", title="Alpha")
    await _set_repo(pool, proj, "acme-org/ocellio")
    monkeypatch.setattr(github_app, "project_connection_status",
                        _fake_status({proj: "connected_stale"}))
    monkeypatch.setattr(github_app, "get_app", _fake_app)
    monkeypatch.setattr(github_app, "latest_push", _fake_latest_push(30))
    async with pool.acquire() as conn:
        d = await project_detail(conn, proj)
    assert d["conn_badge"]["text"] == "GitHub ⚠ seit 30 Tagen still"
    assert d["latest_push"]["line"].startswith("Letzter Push ")


@pytest.mark.asyncio
async def test_project_detail_commit_count_and_no_commit_group(pool, seed_node, seed_edge):
    """commit nodes are members (part_of) but do NOT appear under "Content
    by kind" — they are counters in the head + push rows in the history."""
    proj = await seed_node(kind="project", title="Alpha")
    doc = await seed_node(kind="document", title="Doku")
    c1 = await seed_node(kind="commit", title="feat: a")
    c2 = await seed_node(kind="commit", title="fix: b")
    await seed_edge(doc, proj, label="part_of")
    await seed_edge(c1, proj, label="part_of")
    await seed_edge(c2, proj, label="part_of")
    async with pool.acquire() as conn:
        d = await project_detail(conn, proj)
    assert [g["kind"] for g in d["kind_groups"]] == ["document"]
    assert d["commit_count"] == 2
    assert d["conn_status"] == "no_repo" and d["conn_badge"] is None


@pytest.mark.asyncio
async def test_project_rows_badge_label_and_stale_days(pool, seed_node, monkeypatch):
    still = await seed_node(kind="project", title="Still")
    ohne = await seed_node(kind="project", title="Ohne")
    await _set_repo(pool, still, "acme-org/ocellio")
    monkeypatch.setattr(github_app, "project_connection_status",
                        _fake_status({still: "connected_stale", ohne: "no_repo"}))
    monkeypatch.setattr(github_app, "get_app", _fake_app)
    monkeypatch.setattr(github_app, "latest_push", _fake_latest_push(30))
    async with pool.acquire() as conn:
        rows = await project_rows(conn)
    r_still = next(r for r in rows if r["name"] == "Still")
    r_ohne = next(r for r in rows if r["name"] == "Ohne")
    assert r_still["conn_status"] == "connected_stale"
    assert r_still["conn_label"] == github_app.STATUS_LABEL["connected_stale"]
    assert r_still["conn_badge"]["text"] == "GitHub ⚠ quiet for 30 days"
    assert r_ohne["conn_badge"] is None and r_ohne["conn_label"] == github_app.STATUS_LABEL["no_repo"]


@pytest.mark.asyncio
async def test_project_rows_not_installed_badge_carries_owner(pool, seed_node, monkeypatch):
    proj = await seed_node(kind="project", title="Alpha")
    await _set_repo(pool, proj, "https://github.com/acme-org/ocellio")
    monkeypatch.setattr(github_app, "project_connection_status",
                        _fake_status({proj: "not_installed"}))
    monkeypatch.setattr(github_app, "get_app", _fake_app)
    async with pool.acquire() as conn:
        rows = await project_rows(conn)
    r = next(r for r in rows if r["name"] == "Alpha")
    assert r["conn_badge"] == {"text": "Install the GitHub app for acme-org",
                               "href": "https://github.com/apps/ocellio/installations/new",
                               "external": True}
