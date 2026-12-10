"""Admin page /integrations/github (GitHub App, plan task 9): states A/B,
manifest form only with ENC key, CSP form-action only on this page,
callback (conversion mocked), repo↔project assignment, secret/clear,
admin gate, no inline style, legacy OAuth module removed."""
from __future__ import annotations

import html
import importlib.util
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from starlette.responses import Response
from uuid_extensions import uuid7

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.integrations import github_app
from ocellio.settings import settings
from ocellio.web.security import CSP, apply_security_headers, csp_with_form_action
from ocellio.web.timefmt import fmt_datetime

_TPL = Path("src/ocellio/web/templates/github_settings.html")


@pytest.fixture(autouse=True)
def _enc_key(monkeypatch):
    monkeypatch.setattr(settings, "webhook_enc_key", Fernet.generate_key().decode())


def _csrf(page: str) -> str:
    m = re.search(r'name="csrf_token" value="([^"]+)"', page)
    assert m, "csrf token not found"
    return m.group(1)


def _state(page: str) -> str:
    m = re.search(r'settings/apps/new\?state=([A-Za-z0-9_\-]+)"', page)
    assert m, "manifest form with state not found"
    return m.group(1)


async def _project(pool, *, repo: str | None = None, title: str = "P") -> str:
    pid = str(uuid7())
    props = json.dumps({"github_repo": repo} if repo else {})
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO nodes (id, kind, title, body, properties, context, status, last_event_seq)"
            " VALUES ($1::uuid,'project',$2,'',$3::jsonb,'dev','active',0)", pid, title, props)
    return pid


async def _app(pool, *, name: str = "ocellio", secret: str = "whs_1") -> None:
    async with pool.acquire() as conn:
        await github_app.store_app(
            conn, app_id=4711, slug="ocellio-test", name=name,
            html_url="https://github.com/apps/ocellio-test", owner_login="owner",
            webhook_secret=secret, created_by=None)


async def _installation(pool, *, iid: int, login: str, selection: str = "all",
                        repos: tuple[str, ...] = ()) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO github_installations (installation_id, account_login, account_type,"
            " repository_selection) VALUES ($1, $2, 'Organization', $3)", iid, login, selection)
        for full in repos:
            await conn.execute(
                "INSERT INTO github_repos (full_name, installation_id) VALUES ($1, $2)",
                full, iid)


async def _unassigned_push(pool, *, repo: str, delivery: str = "d-1") -> None:
    commits = json.dumps([{"sha": "a" * 40, "short_sha": "aaaaaaa", "title": "feat: x",
                           "url": f"https://github.com/{repo}/commit/{'a' * 40}",
                           "author": "n", "at": "2026-09-10T10:00:00Z", "refs": []}])
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO github_pushes (delivery_id, project_id, repo, ref, branch,"
            " is_default_branch, commit_count, commits)"
            " VALUES ($1, NULL, $2, 'refs/heads/main', 'main', true, 1, $3::jsonb)",
            delivery, repo, commits)


async def _admin(seed_user, mint_session, *, is_admin: bool = True) -> dict:
    uid = await seed_user(is_admin=is_admin)
    return {COOKIE_NAME: await mint_session(uid)}


# --- csp_with_form_action ----------------------------------------------------

def test_csp_with_form_action_widens_only_form_action():
    r = apply_security_headers(Response("ok"))
    csp_with_form_action(r, "https://github.com")
    got = r.headers["Content-Security-Policy"]
    assert "form-action 'self' https://github.com" in got
    assert got.replace("form-action 'self' https://github.com", "form-action 'self'") == CSP


def test_csp_with_form_action_without_hosts_is_noop():
    r = apply_security_headers(Response("ok"))
    csp_with_form_action(r)
    assert r.headers["Content-Security-Policy"] == CSP


# --- State A: no app ----------------------------------------------------

async def test_state_a_without_enc_key_shows_banner_and_no_form(
        client_factory, seed_user, mint_session, monkeypatch):
    monkeypatch.setattr(settings, "webhook_enc_key", "")
    async with client_factory(await _admin(seed_user, mint_session)) as c:
        r = await c.get("/integrations/github")
    assert r.status_code == 200
    assert "OCELLIO_WEBHOOK_ENC_KEY" in r.text
    assert 'name="manifest"' not in r.text
    # Ruling K4: the heading stays, the creation PATH disappears without a key.
    assert "Create GitHub app ↗" not in r.text
    assert "github.com/settings/apps/new" not in r.text


async def test_state_a_with_enc_key_renders_manifest_form_state_cookie_and_csp(
        client_factory, seed_user, mint_session):
    async with client_factory(await _admin(seed_user, mint_session)) as c:
        r = await c.get("/integrations/github")
    assert r.status_code == 200
    state = _state(r.text)
    assert "Create GitHub app ↗" in r.text
    assert f'action="https://github.com/settings/apps/new?state={state}"' in r.text
    m = re.search(r"name=\"manifest\" value='([^']*)'", r.text)
    assert m, "hidden manifest input missing"
    assert json.loads(html.unescape(m.group(1))) == github_app.build_manifest(settings.rp_origin)
    cookies = [h for h in r.headers.get_list("set-cookie") if h.startswith("gh_app_state=")]
    assert len(cookies) == 1
    ck = cookies[0].lower()
    assert f"gh_app_state={state}".lower() in ck
    assert "path=/integrations/github/callback" in ck and "httponly" in ck
    assert "samesite=lax" in ck and "max-age=3600" in ck
    csp = r.headers["content-security-policy"]
    assert "form-action 'self' https://github.com" in csp
    assert csp.replace("form-action 'self' https://github.com", "form-action 'self'") == CSP
    assert "style=" not in r.text


async def test_csp_form_action_stays_self_on_other_pages(
        client_factory, seed_user, mint_session):
    async with client_factory(await _admin(seed_user, mint_session)) as c:
        r = await c.get("/webhooks")
    assert r.status_code == 200
    assert r.headers["content-security-policy"] == CSP


# --- Callback -----------------------------------------------------------------

async def test_callback_converts_stores_app_and_flashes(
        pool, client_factory, seed_user, mint_session, monkeypatch):
    calls: list[str] = []

    async def fake_convert(code: str) -> dict:
        calls.append(code)
        return {"app_id": 4711, "slug": "ocellio-test", "name": "ocellio (test)",
                "html_url": "https://github.com/apps/ocellio-test", "owner_login": "owner",
                "webhook_secret": "whs_from_github"}

    monkeypatch.setattr(github_app, "convert_manifest", fake_convert)
    cookies = await _admin(seed_user, mint_session) | {"gh_app_state": "st-1"}
    async with client_factory(cookies) as c:
        r = await c.get("/integrations/github/callback?code=xyz&state=st-1")
        assert r.status_code == 303
        assert r.headers["location"] == "/integrations/github"
        page = await c.get("/integrations/github")
    assert calls == ["xyz"]
    assert "GitHub app “ocellio (test)”" in page.text
    assert "created — now install it on your accounts." in page.text
    async with pool.acquire() as conn:
        app = await github_app.get_app(conn)
        secret = await github_app.get_webhook_secret(conn)
    assert app is not None and app["slug"] == "ocellio-test" and app["app_id"] == 4711
    assert secret == "whs_from_github"


async def test_callback_state_mismatch_does_not_convert(
        pool, client_factory, seed_user, mint_session, monkeypatch):
    async def boom(code: str) -> dict:
        raise AssertionError("must not convert on state mismatch")

    monkeypatch.setattr(github_app, "convert_manifest", boom)
    cookies = await _admin(seed_user, mint_session) | {"gh_app_state": "real"}
    async with client_factory(cookies) as c:
        r = await c.get("/integrations/github/callback?code=xyz&state=forged")
        assert r.status_code == 303
        page = await c.get("/integrations/github")
    assert "could not be matched (state)" in page.text
    async with pool.acquire() as conn:
        assert await github_app.get_app(conn) is None


@pytest.mark.parametrize("code,fragment", [
    ("code_expired", "expired or is invalid"),
    ("network_error", "could not be reached"),
    ("conversion_invalid", "unexpected response"),
])
async def test_callback_error_codes_flash(
        pool, client_factory, seed_user, mint_session, monkeypatch, code, fragment):
    async def failing(c: str) -> dict:
        raise github_app.GitHubAppError(code)

    monkeypatch.setattr(github_app, "convert_manifest", failing)
    cookies = await _admin(seed_user, mint_session) | {"gh_app_state": "st-1"}
    async with client_factory(cookies) as c:
        r = await c.get("/integrations/github/callback?code=xyz&state=st-1")
        assert r.status_code == 303
        page = await c.get("/integrations/github")
    assert fragment in page.text
    async with pool.acquire() as conn:
        assert await github_app.get_app(conn) is None


async def test_callback_without_enc_key_flashes_and_skips_conversion(
        pool, client_factory, seed_user, mint_session, monkeypatch):
    monkeypatch.setattr(settings, "webhook_enc_key", "")

    async def boom(code: str) -> dict:
        raise AssertionError("must not convert without ENC key")

    monkeypatch.setattr(github_app, "convert_manifest", boom)
    cookies = await _admin(seed_user, mint_session) | {"gh_app_state": "st-1"}
    async with client_factory(cookies) as c:
        r = await c.get("/integrations/github/callback?code=xyz&state=st-1")
        assert r.status_code == 303
        page = await c.get("/integrations/github")
    # the flash (not only the banner): the banner says „hier die App anlegen"
    assert "then create the app again." in page.text
    async with pool.acquire() as conn:
        assert await github_app.get_app(conn) is None


async def test_callback_error_param_is_not_reflected(client_factory, seed_user, mint_session):
    evil = "PWNED-call-this-number"
    async with client_factory(await _admin(seed_user, mint_session)) as c:
        r = await c.get(f"/integrations/github/callback?error={evil}")
        assert r.status_code == 303
        assert evil not in r.headers.get("set-cookie", "")
        page = await c.get("/integrations/github")
    assert evil not in page.text
    assert "Creating the app on GitHub was cancelled." in page.text


# --- State B: app present ---------------------------------------------------

async def test_state_b_renders_head_checklist_installations_and_overview(
        pool, client_factory, seed_user, mint_session):
    await _app(pool, name="ocellio (test)")
    pid = await _project(pool, repo="acme-org/ocellio", title="Ocellio Core")
    await _installation(pool, iid=42, login="acme-org",
                        repos=("acme-org/ocellio", "acme-org/altbestand"))
    await _installation(pool, iid=43, login="fremdling", selection="selected")
    async with client_factory(await _admin(seed_user, mint_session)) as c:
        r = await c.get("/integrations/github")
    assert r.status_code == 200
    body = r.text
    assert 'name="manifest"' not in body                        # no manifest form in B
    assert 'href="https://github.com/apps/ocellio-test"' in body and "ocellio (test)" in body
    assert "Webhook not confirmed yet" in body
    assert "Secret can be decrypted" in body
    # Owner checklist: acme-org installed
    assert "<code>acme-org</code>" in body and "✓ installed" in body
    # Installations: own + foreign; notice only for the foreign one
    assert "<code>fremdling</code>" in body
    assert body.count("uninstall it on GitHub") == 1
    # Repos ↔ projects: repo row with project and assignment form
    assert "<code>acme-org/ocellio</code>" in body and "Ocellio Core" in body
    assert f'<option value="{pid}" selected>' in body
    assert 'action="/integrations/github/assign"' in body and ">Disconnect<" in body
    assert 'action="/integrations/github/secret"' in body
    assert 'action="/integrations/github/clear"' in body
    # Ruling K5: a repo without a project carries no STATUS_LABEL but its own
    # text (translated) — the raw code must never show through.
    assert "<code>acme-org/altbestand</code>" in body
    assert "No project assigned" in body and ">unassigned<" not in body
    assert "No unassigned pushes" in body
    assert "tbl-scroll" in body and "style=" not in body


async def test_state_b_shows_ping_time_and_undecryptable_secret(
        pool, client_factory, seed_user, mint_session, monkeypatch):
    await _app(pool)
    async with pool.acquire() as conn:
        await github_app.stamp_ping(conn)
        ping = (await github_app.get_app(conn))["ping_received_at"]
    # different key → stored secret no longer decryptable
    monkeypatch.setattr(settings, "webhook_enc_key", Fernet.generate_key().decode())
    async with client_factory(await _admin(seed_user, mint_session)) as c:
        r = await c.get("/integrations/github")
    assert f"Webhook confirmed {fmt_datetime(ping, now=datetime.now(timezone.utc))}" in r.text
    assert "Secret cannot be decrypted" in r.text


# --- Assignment / secret / clear -----------------------------------------------

async def test_assign_sets_github_repo_and_adopts_unassigned_pushes(
        pool, client_factory, seed_user, mint_session):
    await _app(pool)
    pid = await _project(pool, title="Ocellio Core")
    await _unassigned_push(pool, repo="acme-org/ocellio")
    async with client_factory(await _admin(seed_user, mint_session)) as c:
        page = await c.get("/integrations/github")
        assert "Unassigned pushes (7 days)" in page.text
        assert "<code>acme-org/ocellio</code>" in page.text
        r = await c.post("/integrations/github/assign",
                         data={"csrf_token": _csrf(page.text), "repo": "acme-org/ocellio",
                               "project_id": pid})
        assert r.status_code == 303 and r.headers["location"] == "/integrations/github"
        after = await c.get("/integrations/github")
    assert "acme-org/ocellio ↔ Ocellio Core connected." in after.text
    assert "No unassigned pushes" in after.text
    async with pool.acquire() as conn:
        repo = await conn.fetchval(
            "SELECT properties->>'github_repo' FROM nodes WHERE id=$1::uuid", pid)
        n = await conn.fetchval(
            "SELECT count(*) FROM github_pushes WHERE delivery_id='d-1' AND project_id=$1::uuid",
            pid)
        latest = await github_app.latest_push(conn, pid)
        still_open = await github_app.unassigned_pushes(conn, days=7)
    assert repo == "acme-org/ocellio"
    assert n == 1
    assert latest is not None and latest["branch"] == "main"
    assert [u for u in still_open if u["repo"] == "acme-org/ocellio"] == []


async def test_assign_with_empty_project_detaches(
        pool, client_factory, seed_user, mint_session):
    await _app(pool)
    pid = await _project(pool, repo="acme-org/ocellio", title="Ocellio Core")
    async with client_factory(await _admin(seed_user, mint_session)) as c:
        page = await c.get("/integrations/github")
        r = await c.post("/integrations/github/assign",
                         data={"csrf_token": _csrf(page.text), "repo": "acme-org/ocellio",
                               "project_id": ""})
        assert r.status_code == 303
        after = await c.get("/integrations/github")
    assert "Connection removed." in after.text
    async with pool.acquire() as conn:
        repo = await conn.fetchval(
            "SELECT properties->>'github_repo' FROM nodes WHERE id=$1::uuid", pid)
    assert repo is None


async def test_secret_rotation_and_clear(pool, client_factory, seed_user, mint_session):
    await _app(pool, secret="old")
    async with client_factory(await _admin(seed_user, mint_session)) as c:
        page = await c.get("/integrations/github")
        r = await c.post("/integrations/github/secret",
                         data={"csrf_token": _csrf(page.text), "secret": "  new-secret  "})
        assert r.status_code == 303
        mid = await c.get("/integrations/github")
        assert "Webhook secret saved." in mid.text
        async with pool.acquire() as conn:
            assert await github_app.get_webhook_secret(conn) == "new-secret"
        r2 = await c.post("/integrations/github/clear", data={"csrf_token": _csrf(mid.text)})
        assert r2.status_code == 303
        end = await c.get("/integrations/github")
    assert "GitHub app removed." in end.text
    assert "Create GitHub app ↗" in end.text            # back in state A
    async with pool.acquire() as conn:
        assert await github_app.get_app(conn) is None


async def test_non_admin_get_403_and_post_303_with_flash(
        client_factory, seed_user, mint_session):
    async with client_factory(await _admin(seed_user, mint_session, is_admin=False)) as c:
        r = await c.get("/integrations/github")
        assert r.status_code == 403
        assert "Admins only." in r.text
        p = await c.post("/integrations/github/assign",
                         data={"csrf_token": "x", "repo": "a/b", "project_id": ""})
        assert p.status_code == 303 and p.headers["location"] == "/integrations/github"
        assert "ocellio_flash" in p.headers.get("set-cookie", "")
        cb = await c.get("/integrations/github/callback?code=x&state=y")
        assert cb.status_code == 303


# --- Cleanup / markup rules ---------------------------------------------------

def test_legacy_oauth_module_and_tests_are_gone():
    """Forward guard: the OAuth module is gone (phase 1) and with it, since
    phase 2, the legacy route including legacy status values (spec §8)."""
    assert importlib.util.find_spec("ocellio.integrations.github") is None
    assert not Path("src/ocellio/integrations/github.py").exists()
    assert not Path("tests/test_github_integration.py").exists()
    assert not Path("tests/web/test_github_oauth.py").exists()
    for py in ("src/ocellio/web/integrations.py", "src/ocellio/web/webhooks.py"):
        assert "integrations import github as" not in Path(py).read_text(), py
    assert "/github/{slug}" not in Path("src/ocellio/hooks/router.py").read_text()
    assert not [s for s in github_app.STATUSES if s.startswith("legacy_")]


def test_template_is_german_without_inline_style():
    src = _TPL.read_text()
    assert "style=" not in src
    assert "tbl-scroll" in src
    for en in ("Save OAuth App", "Connect GitHub", "Admins only", "OAuth App"):
        assert en not in src, en


# --- Assignment: error and multi-path cases (review round 1) ---------------------

async def test_detach_reports_failure_when_the_write_fails(
        pool, client_factory, seed_user, mint_session, monkeypatch):
    """Regression: the unlink path discarded the return value of set_project_repo
    and reported „Verbindung gelöst." even when the write failed."""
    await _app(pool)
    pid = await _project(pool, repo="acme-org/ocellio", title="Ocellio Core")

    async def failing(_pool, project_id, repo, *, actor):
        return False

    monkeypatch.setattr(github_app, "set_project_repo", failing)
    async with client_factory(await _admin(seed_user, mint_session)) as c:
        page = await c.get("/integrations/github")
        r = await c.post("/integrations/github/assign",
                         data={"csrf_token": _csrf(page.text), "repo": "acme-org/ocellio",
                               "project_id": ""})
        assert r.status_code == 303
        after = await c.get("/integrations/github")
    assert "Removing failed — please try again." in after.text
    assert "Connection removed." not in after.text
    async with pool.acquire() as conn:
        repo = await conn.fetchval(
            "SELECT properties->>'github_repo' FROM nodes WHERE id=$1::uuid", pid)
    assert repo == "acme-org/ocellio"


async def test_detach_clears_every_project_sharing_the_repo(
        pool, client_factory, seed_user, mint_session):
    """A repo can be attached to several projects (also with different spelling) —
    unlinking detaches all of them, foreign assignments stay untouched."""
    await _app(pool)
    a = await _project(pool, repo="acme-org/ocellio", title="Ocellio Core")
    b = await _project(pool, repo="https://github.com/acme-org/ocellio.git", title="Docs")
    other = await _project(pool, repo="acme-org/andere", title="Andere")
    async with client_factory(await _admin(seed_user, mint_session)) as c:
        page = await c.get("/integrations/github")
        r = await c.post("/integrations/github/assign",
                         data={"csrf_token": _csrf(page.text), "repo": "acme-org/ocellio",
                               "project_id": ""})
        assert r.status_code == 303
        after = await c.get("/integrations/github")
    assert "Connection removed." in after.text
    async with pool.acquire() as conn:
        rows = {str(r["id"]): r["repo"] for r in await conn.fetch(
            "SELECT id, properties->>'github_repo' AS repo FROM nodes WHERE kind='project'")}
    assert rows[a] is None and rows[b] is None
    assert rows[other] == "acme-org/andere"


async def test_detach_matches_the_repo_case_insensitively(
        pool, client_factory, seed_user, mint_session):
    """Regression: the project carried GitHub's spelling, the admin unlinked the
    lowercase one — the comparison ran case-sensitively into the void, all([]) was True
    and the page reported „Verbindung gelöst." without removing the key."""
    await _app(pool)
    pid = await _project(pool, repo="Acme-Org/Ocellio", title="Ocellio Core")
    async with client_factory(await _admin(seed_user, mint_session)) as c:
        page = await c.get("/integrations/github")
        r = await c.post("/integrations/github/assign",
                         data={"csrf_token": _csrf(page.text), "repo": "acme-org/ocellio",
                               "project_id": ""})
        assert r.status_code == 303
        after = await c.get("/integrations/github")
    assert "Connection removed." in after.text
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT properties ? 'github_repo' AS has_key,"
            " properties->>'github_repo' AS repo FROM nodes WHERE id=$1::uuid", pid)
    assert row["has_key"] is False and row["repo"] is None


async def test_detach_without_matching_project_skips_the_write(
        pool, client_factory, seed_user, mint_session, monkeypatch):
    """No active project carries the repo: no write, still success (idempotent)."""
    await _app(pool)
    await _project(pool, title="Ohne Repo")
    calls: list[str] = []

    async def spy(_pool, project_id, repo, *, actor):
        calls.append(project_id)
        return True

    monkeypatch.setattr(github_app, "set_project_repo", spy)
    async with client_factory(await _admin(seed_user, mint_session)) as c:
        page = await c.get("/integrations/github")
        r = await c.post("/integrations/github/assign",
                         data={"csrf_token": _csrf(page.text), "repo": "acme-org/ocellio",
                               "project_id": ""})
        assert r.status_code == 303
        after = await c.get("/integrations/github")
    assert "Connection removed." in after.text
    assert calls == []


async def test_assign_failure_flashes_and_keeps_pushes_unassigned(
        pool, client_factory, seed_user, mint_session, monkeypatch):
    """If the repo write fails, the open pushes are not re-attached either."""
    await _app(pool)
    pid = await _project(pool, title="Ocellio Core")
    await _unassigned_push(pool, repo="acme-org/ocellio")

    async def failing(_pool, project_id, repo, *, actor):
        return False

    monkeypatch.setattr(github_app, "set_project_repo", failing)
    async with client_factory(await _admin(seed_user, mint_session)) as c:
        page = await c.get("/integrations/github")
        r = await c.post("/integrations/github/assign",
                         data={"csrf_token": _csrf(page.text), "repo": "acme-org/ocellio",
                               "project_id": pid})
        assert r.status_code == 303
        after = await c.get("/integrations/github")
    assert "Assignment failed — please try again." in after.text
    async with pool.acquire() as conn:
        still_open = await github_app.unassigned_pushes(conn, days=7)
    assert [u["repo"] for u in still_open] == ["acme-org/ocellio"]


@pytest.mark.parametrize("form,fragment", [
    ({"repo": "   ", "project_id": ""}, "Invalid repo."),
    ({"repo": "acme-org/ocellio", "project_id": "kein-uuid"}, "Project not found."),
    ({"repo": "acme-org/ocellio", "project_id": str(uuid7())}, "Project not found."),
])
async def test_assign_rejects_bad_repo_or_unknown_project(
        pool, client_factory, seed_user, mint_session, form, fragment):
    await _app(pool)
    async with client_factory(await _admin(seed_user, mint_session)) as c:
        page = await c.get("/integrations/github")
        r = await c.post("/integrations/github/assign",
                         data={"csrf_token": _csrf(page.text), **form})
        assert r.status_code == 303
        after = await c.get("/integrations/github")
    assert fragment in after.text


async def test_secret_rejects_empty_value(pool, client_factory, seed_user, mint_session):
    await _app(pool, secret="old")
    async with client_factory(await _admin(seed_user, mint_session)) as c:
        page = await c.get("/integrations/github")
        r = await c.post("/integrations/github/secret",
                         data={"csrf_token": _csrf(page.text), "secret": "   "})
        assert r.status_code == 303
        after = await c.get("/integrations/github")
    assert "Please paste the webhook secret." in after.text
    async with pool.acquire() as conn:
        assert await github_app.get_webhook_secret(conn) == "old"


async def test_secret_without_app_is_rejected(pool, client_factory, seed_user, mint_session):
    """Second tab: form from state B, app removed in the meantime."""
    await _app(pool)
    async with client_factory(await _admin(seed_user, mint_session)) as c:
        page = await c.get("/integrations/github")
        async with pool.acquire() as conn:
            await github_app.clear_app(conn)
        r = await c.post("/integrations/github/secret",
                         data={"csrf_token": _csrf(page.text), "secret": "neu"})
        assert r.status_code == 303
        after = await c.get("/integrations/github")
    assert "No GitHub app yet." in after.text


# ---- CSS (tied to ASSET_V, see test_asset_version.py) --------------------

def test_secret_and_remove_buttons_are_touch_targets():
    """§5.5: The two buttons of this page („Secret speichern“, „GitHub-App
    entfernen“) are not in an .acard-actions container; without a rule of their own
    the base rule `button { padding: 8px 16px }` yields only 41px."""
    css = (Path(__file__).resolve().parents[2]
           / "src" / "ocellio" / "web" / "static" / "components.css").read_text()
    marker = ".gh-secret button, .gh-remove form button {"
    assert marker in css
    rule = css.split(marker, 1)[1].split("}", 1)[0]
    assert "min-height: 44px" in rule
    tpl = _TPL.read_text(encoding="utf-8")
    assert 'class="token-create gh-secret"' in tpl
