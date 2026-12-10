"""App-Webhook POST /hooks/github (Spec §6.2/§6.3)."""
from __future__ import annotations

import hashlib
import hmac
import importlib
import json
import urllib.parse as _ulp

import pytest
from cryptography.fernet import Fernet

from ocellio.integrations import github_app
from ocellio.settings import settings

hooks_router = importlib.import_module("ocellio.hooks.router")

APP_ID = 4711
SECRET = "whsec-test-secret"
INST = 42
REPO = "acme-org/ocellio"


@pytest.fixture(autouse=True)
def _enc_key(monkeypatch):
    monkeypatch.setattr(settings, "webhook_enc_key", Fernet.generate_key().decode())


@pytest.fixture(autouse=True)
def _reset_app_limiters():
    """Modul-globale Limiter zwischen Tests leeren (Muster tests/conftest.py)."""
    def _clear():
        for name in ("_APP_RATE_IP", "_APP_RATE_INST"):
            lim = getattr(hooks_router, name, None)
            if lim is not None:
                lim._hits.clear()
    _clear()
    yield
    _clear()


def _sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _commit(sha: str, message: str) -> dict:
    return {"id": sha, "distinct": True, "message": message,
            "url": f"https://github.com/{REPO}/commit/{sha}",
            "timestamp": "2026-09-10T08:00:00Z",
            "author": {"name": "owner", "email": "n@x.test"}}


def _push_payload(*, commits: list[dict], repo: str = REPO,
                  ref: str = "refs/heads/main", installation_id: int | None = INST,
                  deleted: bool = False) -> dict:
    after = commits[-1]["id"] if commits else "0" * 40
    payload = {
        "ref": ref, "before": "1" * 40, "after": after, "created": False,
        "deleted": deleted, "forced": False,
        "compare": f"https://github.com/{repo}/compare/{'1' * 12}...{after[:12]}",
        "repository": {"full_name": repo, "default_branch": "main"},
        "pusher": {"name": "owner"},
        "commits": commits,
        "head_commit": commits[-1] if commits else None,
    }
    if installation_id is not None:
        payload["installation"] = {"id": installation_id}
    return payload


def _body(payload: dict) -> bytes:
    return json.dumps(payload).encode()


async def _post(client, body: bytes, *, event: str = "push", secret: str = SECRET,
                delivery: str | None = "d-1",
                content_type: str = "application/json", signed: bool = True):
    headers = {"X-GitHub-Event": event, "Content-Type": content_type}
    if signed:
        headers["X-Hub-Signature-256"] = _sign(secret, body)
    if delivery is not None:
        headers["X-GitHub-Delivery"] = delivery
    return await client.post("/hooks/github", content=body, headers=headers)


async def _mk_app(pool) -> None:
    async with pool.acquire() as conn:
        await github_app.store_app(
            conn, app_id=APP_ID, slug="ocellio-test", name="ocellio",
            html_url="https://github.com/apps/ocellio-test", owner_login="owner",
            webhook_secret=SECRET, created_by=None)


def _installation_payload(*, installation_id: int = INST, app_id: int = APP_ID,
                          login: str = "acme-org", repos: tuple[str, ...] = (REPO,),
                          action: str = "created") -> dict:
    return {
        "action": action,
        "installation": {
            "id": installation_id, "app_id": app_id,
            "account": {"login": login, "type": "Organization"},
            "repository_selection": "all",
        },
        "repositories": [{"full_name": r, "name": r.split("/")[1], "private": False}
                         for r in repos],
    }


async def _mk_installation(pool, **kw) -> None:
    async with pool.acquire() as conn:
        assert await github_app.upsert_installation(conn, _installation_payload(**kw))


async def _mk_project(pool, seed_node, repo: str | None, *, title: str = "ocellio",
                      context: str = "dev") -> str:
    pid = await seed_node(kind="project", title=title, context=context)
    if repo is not None:
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE nodes SET properties = jsonb_build_object('github_repo', $2::text) "
                "WHERE id = $1::uuid", pid, repo)
    return pid


def _short(node_id: str) -> str:
    """Short id = last 8 hex digits of the UUID (spec §2)."""
    return node_id.replace("-", "")[-8:]


async def _push_rows(pool) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT delivery_id, project_id::text AS project_id, repo, branch, "
            "commit_count FROM github_pushes ORDER BY id")
    return [dict(r) for r in rows]


async def _push_commits(pool) -> list[dict]:
    """commits jsonb of the first push row (asyncpg returns jsonb without a codec as str)."""
    async with pool.acquire() as conn:
        raw = await conn.fetchval("SELECT commits FROM github_pushes ORDER BY id LIMIT 1")
    return raw if isinstance(raw, list) else json.loads(raw)


async def _commit_nodes(pool) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id::text AS id, title, context, properties->>'sha' AS sha "
            "FROM nodes WHERE kind='commit' ORDER BY created_at")
    return [dict(r) for r in rows]


async def _edges_from(pool, node_id: str) -> set[tuple[str, str]]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT label, dst_id::text AS dst FROM edges "
            "WHERE src_id = $1::uuid AND valid_to IS NULL", node_id)
    return {(r["label"], r["dst"]) for r in rows}


# ---------------------------------------------------------------------------
# Guards + Dispatch (Spec §6.2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_app_hook_without_app_401_secret_unavailable(client_factory):
    body = _body(_push_payload(commits=[_commit("a" * 40, "x")]))
    async with client_factory() as c:
        r = await _post(c, body)
    assert r.status_code == 401
    assert r.json()["detail"] == "secret unavailable"


@pytest.mark.asyncio
async def test_app_hook_bad_signature_401(pool, client_factory):
    await _mk_app(pool)
    body = _body(_push_payload(commits=[_commit("a" * 40, "x")]))
    async with client_factory() as c:
        r_wrong = await _post(c, body, secret="not-the-secret")
        r_none = await _post(c, body, signed=False)
    assert r_wrong.status_code == 401 and r_wrong.json()["detail"] == "bad_signature"
    assert r_none.status_code == 401 and r_none.json()["detail"] == "bad_signature"


@pytest.mark.asyncio
async def test_app_hook_missing_delivery_400(pool, client_factory):
    await _mk_app(pool)
    body = _body(_push_payload(commits=[_commit("a" * 40, "x")]))
    async with client_factory() as c:
        r = await _post(c, body, delivery=None)
    assert r.status_code == 400
    assert r.json()["detail"] == "missing delivery id"


@pytest.mark.asyncio
async def test_app_hook_ping_stamps_ping_received_at(pool, client_factory):
    await _mk_app(pool)
    body = _body({"zen": "Keep it logically awesome.", "hook_id": 1})
    async with client_factory() as c:
        r = await _post(c, body, event="ping", delivery="d-ping")
    assert r.status_code == 204
    async with pool.acquire() as conn:
        app = await github_app.get_app(conn)
    assert app is not None and app["ping_received_at"] is not None


@pytest.mark.asyncio
async def test_app_hook_installation_event_upserts(pool, client_factory):
    await _mk_app(pool)
    body = _body(_installation_payload())
    async with client_factory() as c:
        r = await _post(c, body, event="installation", delivery="d-inst")
    assert r.status_code == 204
    async with pool.acquire() as conn:
        insts = await github_app.list_installations(conn)
        active = await github_app.installation_active(conn, INST)
    assert [i["installation_id"] for i in insts] == [INST]
    assert insts[0]["account_login"] == "acme-org" and insts[0]["active"] is True
    assert active is True


@pytest.mark.asyncio
async def test_app_hook_installation_foreign_app_id_204_no_write(pool, client_factory):
    await _mk_app(pool)
    body = _body(_installation_payload(app_id=APP_ID + 1))
    async with client_factory() as c:
        r = await _post(c, body, event="installation", delivery="d-inst-x")
    assert r.status_code == 204
    async with pool.acquire() as conn:
        insts = await github_app.list_installations(conn)
    assert insts == []


@pytest.mark.asyncio
async def test_app_hook_unlisted_event_204(pool, client_factory):
    await _mk_app(pool)
    body = _body({"action": "opened", "issue": {"number": 1}})
    async with client_factory() as c:
        r = await _post(c, body, event="issues", delivery="d-issue")
    assert r.status_code == 204


@pytest.mark.asyncio
async def test_app_hook_installation_repositories_added_and_removed(pool, client_factory):
    """A selective installation releases a repo and restores it (spec §6.2 no. 3)."""
    await _mk_app(pool)
    await _mk_installation(pool)
    extra = "acme-org/extra"
    added = _body({
        "action": "added", "installation": {"id": INST},
        "repository_selection": "selected",
        "repositories_added": [{"full_name": extra, "name": "extra", "private": False}],
    })
    removed = _body({
        "action": "removed", "installation": {"id": INST},
        "repository_selection": "selected",
        "repositories_removed": [{"full_name": extra, "name": "extra", "private": False}],
    })
    async with client_factory() as c:
        r_add = await _post(c, added, event="installation_repositories", delivery="d-repos-1")
        async with pool.acquire() as conn:
            after_add = await conn.fetchrow(
                "SELECT installation_id, removed_at FROM github_repos WHERE full_name = $1",
                extra)
        r_del = await _post(c, removed, event="installation_repositories", delivery="d-repos-2")
    assert (r_add.status_code, r_del.status_code) == (204, 204)
    assert after_add is not None
    assert (after_add["installation_id"], after_add["removed_at"]) == (INST, None)
    async with pool.acquire() as conn:
        after_del = await conn.fetchrow(
            "SELECT removed_at FROM github_repos WHERE full_name = $1", extra)
    assert after_del["removed_at"] is not None


@pytest.mark.asyncio
async def test_app_hook_rate_limit_per_ip_429(pool, client_factory, monkeypatch):
    """The IP limiter acts before the body (spec §6.2 no. 1)."""
    monkeypatch.setattr(hooks_router._APP_RATE_IP, "limit", 1)
    await _mk_app(pool)
    body = _body(_push_payload(commits=[_commit("a" * 40, "x")]))
    async with client_factory() as c:
        r1 = await _post(c, body, delivery="d-ip-1")
        r2 = await _post(c, body, delivery="d-ip-2")
    assert r1.status_code == 204          # unbekannte Installation → ignoriert
    assert r2.status_code == 429 and r2.json()["detail"] == "rate_limited"


@pytest.mark.asyncio
async def test_app_hook_rate_limit_is_per_installation(pool, client_factory, monkeypatch):
    """The installation limiter separates by installation_id (spec §6.2 no. 4): a
    foreign installation of the public app does not displace the owner's deliveries."""
    monkeypatch.setattr(hooks_router._APP_RATE_INST, "limit", 1)
    await _mk_app(pool)
    mine = _body(_push_payload(commits=[_commit("a" * 40, "x")]))
    other = _body(_push_payload(commits=[_commit("b" * 40, "y")], installation_id=INST + 1))
    async with client_factory() as c:
        r_mine = await _post(c, mine, delivery="d-inst-1")
        r_other = await _post(c, other, delivery="d-inst-2")
        r_mine_again = await _post(c, mine, delivery="d-inst-3")
    assert r_mine.status_code == 204
    assert r_other.status_code == 204     # own limiter key → not displaced
    assert r_mine_again.status_code == 429
    assert r_mine_again.json()["detail"] == "rate_limited"


# ---------------------------------------------------------------------------
# Push → Push-Zeilen (Spec §6.3.1–6.3.4)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_push_unknown_installation_204_without_write(pool, client_factory, seed_node):
    await _mk_app(pool)
    await _mk_project(pool, seed_node, REPO)
    body = _body(_push_payload(commits=[_commit("a" * 40, "x")], installation_id=999))
    async with client_factory() as c:
        r = await _post(c, body)
    assert r.status_code == 204
    assert await _push_rows(pool) == []


@pytest.mark.asyncio
async def test_push_tag_deleted_and_empty_204(pool, client_factory, seed_node):
    await _mk_app(pool)
    await _mk_installation(pool)
    await _mk_project(pool, seed_node, REPO)
    tag = _body(_push_payload(commits=[_commit("a" * 40, "x")], ref="refs/tags/v1.0"))
    gone = _body(_push_payload(commits=[], deleted=True, ref="refs/heads/feature"))
    empty = _body(_push_payload(commits=[]))
    async with client_factory() as c:
        r_tag = await _post(c, tag, delivery="d-tag")
        r_del = await _post(c, gone, delivery="d-del")
        r_empty = await _post(c, empty, delivery="d-empty")
    assert (r_tag.status_code, r_del.status_code, r_empty.status_code) == (204, 204, 204)
    assert await _push_rows(pool) == []


@pytest.mark.asyncio
async def test_push_without_project_writes_unassigned_row(pool, client_factory, seed_node):
    await _mk_app(pool)
    await _mk_installation(pool)
    await _mk_project(pool, seed_node, "acme-org/other")   # other repo → no match
    body = _body(_push_payload(commits=[_commit("a" * 40, "feat: x"),
                                        _commit("b" * 40, "fix: y")]))
    async with client_factory() as c:
        r = await _post(c, body)
    assert r.status_code == 200
    assert r.json() == {"pushes": 1, "created": 0, "linked": 0, "skipped": 0,
                        "idempotent_hits": 0}
    rows = await _push_rows(pool)
    assert len(rows) == 1
    assert rows[0]["project_id"] is None
    assert (rows[0]["repo"], rows[0]["branch"], rows[0]["commit_count"]) == (REPO, "main", 2)
    assert await _commit_nodes(pool) == []
    async with pool.acquire() as conn:   # learning upsert of the repo row
        learned = await conn.fetchrow(
            "SELECT last_push_ref, last_push_at FROM github_repos WHERE full_name = $1", REPO)
    assert learned["last_push_ref"] == "refs/heads/main"
    assert learned["last_push_at"] is not None


@pytest.mark.asyncio
async def test_push_two_projects_two_rows(pool, client_factory, seed_node):
    await _mk_app(pool)
    await _mk_installation(pool)
    p1 = await _mk_project(pool, seed_node, REPO, title="P1")
    p2 = await _mk_project(pool, seed_node, f"https://github.com/{REPO}.git", title="P2")
    body = _body(_push_payload(commits=[_commit("a" * 40, "feat: x")]))
    async with client_factory() as c:
        r = await _post(c, body)
    assert r.status_code == 200 and r.json()["pushes"] == 2
    rows = await _push_rows(pool)
    assert sorted(x["project_id"] for x in rows) == sorted([p1, p2])
    assert all(x["delivery_id"] == "d-1" for x in rows)


@pytest.mark.asyncio
async def test_push_redelivery_is_idempotent(pool, client_factory, seed_node):
    await _mk_app(pool)
    await _mk_installation(pool)
    await _mk_project(pool, seed_node, REPO)
    body = _body(_push_payload(commits=[_commit("a" * 40, "feat: x")]))
    async with client_factory() as c:
        r1 = await _post(c, body, delivery="d-same")
        r2 = await _post(c, body, delivery="d-same")
    assert r1.json()["pushes"] == 1 and r1.json()["idempotent_hits"] == 0
    assert r2.status_code == 200
    assert r2.json()["pushes"] == 0 and r2.json()["idempotent_hits"] == 1
    assert len(await _push_rows(pool)) == 1


@pytest.mark.asyncio
async def test_push_form_encoded_payload(pool, client_factory, seed_node):
    await _mk_app(pool)
    await _mk_installation(pool)
    pid = await _mk_project(pool, seed_node, REPO)
    inner = json.dumps(_push_payload(commits=[_commit("a" * 40, "feat: x")]))
    body = ("payload=" + _ulp.quote(inner)).encode()
    async with client_factory() as c:
        r = await _post(c, body, content_type="application/x-www-form-urlencoded")
    assert r.status_code == 200 and r.json()["pushes"] == 1
    rows = await _push_rows(pool)
    assert rows[0]["project_id"] == pid


@pytest.mark.asyncio
async def test_push_body_over_cap_413(pool, client_factory, monkeypatch):
    monkeypatch.setattr(settings, "github_app_max_body_bytes", 100)
    await _mk_app(pool)
    body = b"x" * 5000   # httpx setzt Content-Length=5000 → Pre-Body-Guard
    async with client_factory() as c:
        r = await _post(c, body)
    assert r.status_code == 413
    assert r.json()["detail"] == "payload too large"


# ---------------------------------------------------------------------------
# Referenzen → commit-Nodes (Spec §6.3.5/6)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_push_ref_short_id_creates_commit_node_with_edges(
        pool, client_factory, seed_node, seed_edge):
    await _mk_app(pool)
    await _mk_installation(pool)
    pid = await _mk_project(pool, seed_node, REPO)
    task = await seed_node(kind="task", title="Hook bauen", context="dev")
    await seed_edge(task, pid, label="part_of", context="dev")
    sha = "f00dcafe" * 5
    body = _body(_push_payload(commits=[
        _commit(sha, f"feat(hooks): app webhook\n\nRefs: {_short(task)}"),
        _commit("b" * 40, "chore: no ref"),
    ]))
    async with client_factory() as c:
        r = await _post(c, body)
    assert r.status_code == 200
    assert r.json() == {"pushes": 1, "created": 1, "linked": 1, "skipped": 0,
                        "idempotent_hits": 0}
    nodes = await _commit_nodes(pool)
    assert len(nodes) == 1
    assert (nodes[0]["title"], nodes[0]["context"], nodes[0]["sha"]) == (
        "feat(hooks): app webhook", "dev", sha)
    assert await _edges_from(pool, nodes[0]["id"]) == {("implements", task), ("part_of", pid)}
    async with pool.acquire() as conn:
        ev = await conn.fetchrow(
            "SELECT actor, source, idempotency_key FROM events "
            "WHERE target_id = $1::uuid AND event_type = 'node_created'", nodes[0]["id"])
    assert (ev["actor"], ev["source"]) == ("github", "github")
    assert ev["idempotency_key"] == f"gh:{pid}:{REPO}:{sha}"
    rows = await _push_rows(pool)
    assert rows[0]["commit_count"] == 2


@pytest.mark.asyncio
async def test_push_unresolved_ref_is_skipped(pool, client_factory, seed_node):
    await _mk_app(pool)
    await _mk_installation(pool)
    await _mk_project(pool, seed_node, REPO)
    body = _body(_push_payload(commits=[_commit("a" * 40, "fix: x\n\nRefs: deadbeef")]))
    async with client_factory() as c:
        r = await _post(c, body)
    assert r.status_code == 200
    assert r.json()["skipped"] == 1 and r.json()["created"] == 0
    assert r.json()["pushes"] == 1
    assert await _commit_nodes(pool) == []


@pytest.mark.asyncio
async def test_push_row_lists_unresolved_refs_per_commit(
        pool, client_factory, seed_node, seed_edge):
    """Spec §6.3.5: a mistyped short id becomes visible in the push row
    (skipped_refs per commit), not only in the log and in the response counter."""
    await _mk_app(pool)
    await _mk_installation(pool)
    pid = await _mk_project(pool, seed_node, REPO)
    task = await seed_node(kind="task", title="Hook bauen", context="dev")
    await seed_edge(task, pid, label="part_of", context="dev")
    typo = "deadbeef"
    body = _body(_push_payload(commits=[
        _commit("a" * 40, f"feat: x\n\nRefs: {_short(task)}, {typo}"),
        _commit("b" * 40, "chore: ohne Referenz"),
    ]))
    async with client_factory() as c:
        r = await _post(c, body)
    assert r.status_code == 200 and r.json()["skipped"] == 1
    entries = await _push_commits(pool)
    assert [e["skipped_refs"] for e in entries] == [[typo], []]
    assert entries[0]["refs"] == [_short(task), typo]


@pytest.mark.asyncio
async def test_push_replay_same_sha_adds_only_new_edge(
        pool, client_factory, seed_node, seed_edge):
    """A merge push delivers the same SHA again; the second target has meanwhile become
    a project member → node is replayed, only the new edge arises (own key)."""
    await _mk_app(pool)
    await _mk_installation(pool)
    pid = await _mk_project(pool, seed_node, REPO)
    t1 = await seed_node(kind="task", title="T1", context="dev")
    t2 = await seed_node(kind="task", title="T2", context="dev")
    await seed_edge(t1, pid, label="part_of", context="dev")   # t2 not yet a member
    sha = "c0ffee00" * 5
    body = _body(_push_payload(commits=[
        _commit(sha, f"feat: both\n\nRefs: {_short(t1)}, {_short(t2)}")]))
    async with client_factory() as c:
        r1 = await _post(c, body, delivery="d-first")
    assert r1.json() == {"pushes": 1, "created": 1, "linked": 1, "skipped": 1,
                         "idempotent_hits": 0}
    await seed_edge(t2, pid, label="part_of", context="dev")   # now a member
    async with client_factory() as c:
        r2 = await _post(c, body, delivery="d-merge")
    assert r2.status_code == 200
    assert r2.json() == {"pushes": 1, "created": 0, "linked": 1, "skipped": 0,
                         "idempotent_hits": 1}
    nodes = await _commit_nodes(pool)
    assert len(nodes) == 1
    assert await _edges_from(pool, nodes[0]["id"]) == {
        ("implements", t1), ("implements", t2), ("part_of", pid)}
    async with pool.acquire() as conn:
        key = await conn.fetchval(
            "SELECT idempotency_key FROM events WHERE event_type = 'edge_created' "
            "AND payload->>'dst_id' = $1", t2)
    assert key == f"gh:{nodes[0]['id']}:{t2}"


@pytest.mark.asyncio
async def test_push_replay_two_projects_same_context_each_get_the_edge(
        pool, client_factory, seed_node, seed_edge):
    """The same repo on two projects IN THE SAME context: on replay EACH
    commit node needs its own missing edge. The edge key therefore hangs
    off the node (gh:<node_id>:<target>) instead of the repo — a repo-wide
    key would give the edge only to the node processed first."""
    await _mk_app(pool)
    await _mk_installation(pool)
    p1 = await _mk_project(pool, seed_node, REPO, title="P1")
    p2 = await _mk_project(pool, seed_node, REPO, title="P2")
    t1 = await seed_node(kind="task", title="T1", context="dev")
    t2 = await seed_node(kind="task", title="T2", context="dev")
    for pid in (p1, p2):
        await seed_edge(t1, pid, label="part_of", context="dev")
    sha = "dec0de00" * 5
    body = _body(_push_payload(commits=[
        _commit(sha, f"feat: beide\n\nRefs: {_short(t1)}, {_short(t2)}")]))
    async with client_factory() as c:
        r1 = await _post(c, body, delivery="d-ctx-1")
    assert r1.json() == {"pushes": 2, "created": 2, "linked": 2, "skipped": 2,
                         "idempotent_hits": 0}
    for pid in (p1, p2):
        await seed_edge(t2, pid, label="part_of", context="dev")   # now a member
    async with client_factory() as c:
        r2 = await _post(c, body, delivery="d-ctx-2")
    assert r2.status_code == 200
    assert r2.json() == {"pushes": 2, "created": 0, "linked": 2, "skipped": 0,
                         "idempotent_hits": 2}
    nodes = await _commit_nodes(pool)
    assert len(nodes) == 2
    by_project: dict[str, set[tuple[str, str]]] = {}
    for n in nodes:
        edges = await _edges_from(pool, n["id"])
        owner = next(dst for label, dst in edges if label == "part_of")
        by_project[owner] = edges
    assert sorted(by_project) == sorted([p1, p2])
    for pid in (p1, p2):
        assert by_project[pid] == {("implements", t1), ("implements", t2),
                                   ("part_of", pid)}


@pytest.mark.asyncio
async def test_push_one_repo_two_projects_gets_a_node_per_project(
        pool, client_factory, seed_node, seed_edge):
    """One repo, two projects in different contexts, one reference that resolves in
    both: the node key carries the project id first
    (gh:<project>:<repo>:<sha>), otherwise the commit could exist in only ONE context.
    Redelivery with a new delivery id stays idempotent per project."""
    await _mk_app(pool)
    await _mk_installation(pool)
    p_dev = await _mk_project(pool, seed_node, REPO, title="P dev", context="dev")
    p_priv = await _mk_project(pool, seed_node, REPO, title="P privat", context="privat")
    t_dev = await seed_node(kind="task", title="T dev", context="dev",
                            node_id="06a20001-1111-7111-8111-0000cafe1234")
    t_priv = await seed_node(kind="task", title="T privat", context="privat",
                             node_id="06a20002-2222-7222-8222-1111cafe1234")
    assert _short(t_dev) == _short(t_priv)   # same short id, two contexts
    await seed_edge(t_dev, p_dev, label="part_of", context="dev")
    await seed_edge(t_priv, p_priv, label="part_of", context="privat")
    sha = "abcdef01" * 5
    body = _body(_push_payload(commits=[
        _commit(sha, f"feat: beides\n\nRefs: {_short(t_dev)}")]))
    async with client_factory() as c:
        r1 = await _post(c, body, delivery="d-multi-1")
        r2 = await _post(c, body, delivery="d-multi-2")
    assert r1.json() == {"pushes": 2, "created": 2, "linked": 2, "skipped": 0,
                         "idempotent_hits": 0}
    assert r2.json() == {"pushes": 2, "created": 0, "linked": 0, "skipped": 0,
                         "idempotent_hits": 2}
    nodes = await _commit_nodes(pool)
    assert len(nodes) == 2
    by_ctx = {n["context"]: n for n in nodes}
    assert sorted(by_ctx) == ["dev", "privat"]
    assert await _edges_from(pool, by_ctx["dev"]["id"]) == {
        ("implements", t_dev), ("part_of", p_dev)}
    assert await _edges_from(pool, by_ctx["privat"]["id"]) == {
        ("implements", t_priv), ("part_of", p_priv)}
