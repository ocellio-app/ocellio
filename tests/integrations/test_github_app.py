"""integrations/github_app.py part 1 — normalisation, manifest, conversion,
app store, installations, repos, owner checklist (spec 2026-09-09 §4/§6).
No real network: httpx.AsyncClient.post is replaced via monkeypatch.
seed_node (tests/web/conftest.py) is not available here and knows no
properties — projects are seeded directly via SQL."""
from __future__ import annotations

import json

import httpx
import pytest
from cryptography.fernet import Fernet
from uuid_extensions import uuid7

from ocellio import crypto
from ocellio.integrations import github_app as gha
from ocellio.settings import settings


@pytest.fixture(autouse=True)
def _enc_key(monkeypatch):
    monkeypatch.setattr(settings, "webhook_enc_key", Fernet.generate_key().decode())


# ---------------------------------------------------------------------------
# Constants, error class, normalisation, manifest (no DB, no network)
# ---------------------------------------------------------------------------

def test_status_table_complete_and_english():
    assert len(gha.STATUSES) == 7
    assert gha.STATUSES[0] == "no_repo" and gha.STATUSES[-1] == "connected_stale"
    assert set(gha.STATUS_LABEL) == set(gha.STATUSES)
    assert gha.STATUS_LABEL["connected"] == "GitHub ✓"
    assert gha.STATUS_LABEL["no_repo"] == ""
    assert gha.STATUS_LABEL["app_missing"] == "GitHub app missing"


def test_error_carries_code():
    exc = gha.GitHubAppError("code_expired")
    assert exc.code == "code_expired"
    assert str(exc) == "code_expired"
    detailed = gha.GitHubAppError("conversion_invalid", "http_500")
    assert detailed.code == "conversion_invalid" and detailed.detail == "http_500"


@pytest.mark.parametrize("raw, expected", [
    ("acme-org/ocellio", "acme-org/ocellio"),
    ("  acme-org/ocellio  ", "acme-org/ocellio"),
    ("https://github.com/acme-org/ocellio", "acme-org/ocellio"),
    ("HTTPS://GITHUB.COM/acme-org/ocellio/", "acme-org/ocellio"),
    ("https://github.com/acme-org/ocellio.git", "acme-org/ocellio"),
    ("https://github.com/acme-org/ocellio/tree/main", "acme-org/ocellio"),
    ("git@github.com:acme-org/ocellio.git", "acme-org/ocellio"),
    ("github.com/acme-org/ocellio", "acme-org/ocellio"),
    ("/acme-org/ocellio/", "acme-org/ocellio"),
    ("acme-org/ocellio.git", "acme-org/ocellio"),
])
def test_normalize_repo_valid(raw, expected):
    assert gha.normalize_repo(raw) == expected


@pytest.mark.parametrize("raw", [
    None, "", "   ", "acme-org", "https://github.com/", "/ocellio", "acme-org/",
    "acme org/ocellio", "acme-org/oc ellio",
])
def test_normalize_repo_invalid(raw):
    assert gha.normalize_repo(raw) is None


def test_repo_owner():
    assert gha.repo_owner("acme-org/ocellio") == "acme-org"


def test_install_url():
    assert gha.install_url("ocellio-one") == (
        "https://github.com/apps/ocellio-one/installations/new")


def test_build_manifest_fields_from_origin():
    m = gha.build_manifest("https://ocellio.example.org/")
    assert m["name"] == "ocellio (ocellio.example.org)"
    assert m["url"] == "https://ocellio.example.org"
    assert m["hook_attributes"] == {"url": "https://ocellio.example.org/hooks/github",
                                    "active": True}
    assert m["redirect_url"] == "https://ocellio.example.org/integrations/github/callback"
    assert m["setup_url"] == "https://ocellio.example.org/integrations/github"
    assert m["setup_on_update"] is True
    assert m["public"] is True
    assert m["default_events"] == ["push"]
    assert m["default_permissions"] == {"contents": "read", "metadata": "read"}
    assert m["request_oauth_on_install"] is False
    assert json.loads(json.dumps(m)) == m          # serialisable for the form field


def test_build_manifest_local_origin():
    m = gha.build_manifest("http://localhost:8080")
    assert m["name"] == "ocellio (localhost:8080)"
    assert m["hook_attributes"]["url"] == "http://localhost:8080/hooks/github"


# ---------------------------------------------------------------------------
# Manifest conversion (httpx.AsyncClient.post mocked — never a real network)
# ---------------------------------------------------------------------------

def _mock_post(monkeypatch, *, status: int = 201, body: dict | None = None,
               exc: Exception | None = None) -> list[dict]:
    """Replaces httpx.AsyncClient.post; returns the list of calls (url + kwargs)."""
    calls: list[dict] = []

    async def fake_post(self, url, **kwargs):
        calls.append({"url": str(url), **kwargs})
        if exc is not None:
            raise exc
        return httpx.Response(status, json=body if body is not None else {},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    return calls


_CONVERSION_OK = {
    "id": 4242, "slug": "ocellio-one", "node_id": "MDM6QXBw",
    "owner": {"login": "hikaizen", "type": "User"},
    "name": "ocellio (ocellio.example.org)",
    "html_url": "https://github.com/apps/ocellio-one",
    "client_id": "Iv1.abc", "client_secret": "cs-DISCARD",
    "webhook_secret": "whsec-abc",
    "pem": "-----BEGIN RSA PRIVATE KEY-----DISCARD",
}


async def test_convert_manifest_201_returns_fields_and_discards_pem(monkeypatch):
    calls = _mock_post(monkeypatch, status=201, body=_CONVERSION_OK)
    out = await gha.convert_manifest("c0de")
    assert out == {"app_id": 4242, "slug": "ocellio-one",
                   "name": "ocellio (ocellio.example.org)",
                   "html_url": "https://github.com/apps/ocellio-one",
                   "owner_login": "hikaizen", "webhook_secret": "whsec-abc"}
    assert "pem" not in out and "client_secret" not in out
    assert calls[0]["url"] == "https://api.github.com/app-manifests/c0de/conversions"
    assert calls[0]["headers"]["Accept"] == "application/vnd.github+json"


async def test_convert_manifest_404_is_code_expired(monkeypatch):
    _mock_post(monkeypatch, status=404, body={"message": "Not Found"})
    with pytest.raises(gha.GitHubAppError) as ei:
        await gha.convert_manifest("stale")
    assert ei.value.code == "code_expired"


async def test_convert_manifest_other_status_is_conversion_invalid(monkeypatch):
    _mock_post(monkeypatch, status=500, body={})
    with pytest.raises(gha.GitHubAppError) as ei:
        await gha.convert_manifest("c0de")
    assert ei.value.code == "conversion_invalid"


async def test_convert_manifest_201_without_secret_is_conversion_invalid(monkeypatch):
    _mock_post(monkeypatch, status=201, body={"id": 1, "slug": "x"})
    with pytest.raises(gha.GitHubAppError) as ei:
        await gha.convert_manifest("c0de")
    assert ei.value.code == "conversion_invalid"


async def test_convert_manifest_transport_error_is_network_error(monkeypatch):
    _mock_post(monkeypatch, exc=httpx.ConnectError("boom"))
    with pytest.raises(gha.GitHubAppError) as ei:
        await gha.convert_manifest("c0de")
    assert ei.value.code == "network_error"


async def test_convert_manifest_empty_code_is_conversion_invalid(monkeypatch):
    calls = _mock_post(monkeypatch, status=201, body=_CONVERSION_OK)
    with pytest.raises(gha.GitHubAppError) as ei:
        await gha.convert_manifest("")
    assert ei.value.code == "conversion_invalid"
    assert calls == []                                    # no network call


async def test_convert_manifest_encodes_code_in_path(monkeypatch):
    calls = _mock_post(monkeypatch, status=201, body=_CONVERSION_OK)
    await gha.convert_manifest("a/b?c")
    assert calls[0]["url"] == "https://api.github.com/app-manifests/a%2Fb%3Fc/conversions"


# ---------------------------------------------------------------------------
# App store (github_app, id = 1) — secret never in the get_app dict
# ---------------------------------------------------------------------------

async def _seed_app(conn, *, app_id: int = 4242, slug: str = "ocellio-one",
                    secret: str = "whsec-abc") -> None:
    await gha.store_app(conn, app_id=app_id, slug=slug, name="ocellio (ocellio.example.org)",
                        html_url=f"https://github.com/apps/{slug}", owner_login="hikaizen",
                        webhook_secret=secret, created_by=None)


async def test_store_get_roundtrip_never_exposes_secret(pool):
    async with pool.acquire() as conn:
        assert await gha.get_app(conn) is None
        await _seed_app(conn)
        app = await gha.get_app(conn)
        assert app["app_id"] == 4242
        assert app["slug"] == "ocellio-one"
        assert app["name"] == "ocellio (ocellio.example.org)"
        assert app["html_url"] == "https://github.com/apps/ocellio-one"
        assert app["owner_login"] == "hikaizen"
        assert app["ping_received_at"] is None
        assert app["created_at"] is not None
        assert app["install_url"] == "https://github.com/apps/ocellio-one/installations/new"
        assert app["secret_ok"] is True
        assert "whsec-abc" not in json.dumps(app, default=str)
        assert "webhook_secret" not in app and "webhook_secret_enc" not in app
        assert await gha.get_webhook_secret(conn) == "whsec-abc"


async def test_store_app_twice_replaces_single_row(pool):
    async with pool.acquire() as conn:
        await _seed_app(conn, app_id=1, slug="old")
        await gha.stamp_ping(conn)
        created_at = (await gha.get_app(conn))["created_at"]
        await _seed_app(conn, app_id=2, slug="new", secret="whsec-new")
        assert await conn.fetchval("SELECT count(*) FROM github_app") == 1
        app = await gha.get_app(conn)
        assert (app["app_id"], app["slug"]) == (2, "new")
        assert app["ping_received_at"] is None            # new app → new ping expected
        assert app["created_at"] == created_at            # initial creation stays
        assert await gha.get_webhook_secret(conn) == "whsec-new"


async def test_store_app_without_enc_key_raises_and_writes_nothing(pool, monkeypatch):
    monkeypatch.setattr(settings, "webhook_enc_key", "")
    async with pool.acquire() as conn:
        with pytest.raises(crypto.WebhookCryptoError):
            await _seed_app(conn)
        assert await gha.get_app(conn) is None


async def test_secret_unreadable_after_key_rotation_then_set_secret(pool, monkeypatch):
    async with pool.acquire() as conn:
        await _seed_app(conn)
        monkeypatch.setattr(settings, "webhook_enc_key", Fernet.generate_key().decode())
        assert await gha.get_webhook_secret(conn) is None
        app = await gha.get_app(conn)
        assert app is not None and app["secret_ok"] is False
        await gha.set_webhook_secret(conn, "whsec-rotated")
        assert await gha.get_webhook_secret(conn) == "whsec-rotated"
        assert (await gha.get_app(conn))["secret_ok"] is True


async def test_get_webhook_secret_without_app(pool):
    async with pool.acquire() as conn:
        assert await gha.get_webhook_secret(conn) is None


async def test_stamp_ping_sets_timestamp(pool):
    async with pool.acquire() as conn:
        await gha.stamp_ping(conn)                        # without an app: no-op, no error
        assert await gha.get_app(conn) is None
        await _seed_app(conn)
        await gha.stamp_ping(conn)
        assert (await gha.get_app(conn))["ping_received_at"] is not None


# ---------------------------------------------------------------------------
# Installations & repos
# ---------------------------------------------------------------------------

def _installation_payload(*, action: str = "created", installation_id: int = 101,
                          app_id: int = 4242, login: str = "acme-org",
                          account_type: str = "Organization", selection: str = "selected",
                          repos: tuple[str, ...] = ("acme-org/ocellio",)) -> dict:
    """Realistic shape of the GitHub `installation` event (abridged)."""
    return {
        "action": action,
        "installation": {
            "id": installation_id,
            "app_id": app_id,
            "app_slug": "ocellio-one",
            "account": {"login": login, "id": 9001, "type": account_type},
            "repository_selection": selection,
            "target_type": account_type,
            "events": ["push"],
            "permissions": {"contents": "read", "metadata": "read"},
        },
        "repositories": [
            {"id": 1000 + i, "node_id": "R_x", "name": r.split("/", 1)[1],
             "full_name": r, "private": False}
            for i, r in enumerate(repos)],
        "requester": None,
        "sender": {"login": "hikaizen", "type": "User"},
    }


def _repositories_payload(*, action: str, installation_id: int = 101, app_id: int = 4242,
                          added: tuple[str, ...] = (), removed: tuple[str, ...] = (),
                          selection: str = "selected") -> dict:
    """Shape of the GitHub `installation_repositories` event (abridged)."""
    def _items(names):
        return [{"id": 2000 + i, "node_id": "R_y", "name": r.split("/", 1)[1],
                 "full_name": r, "private": False} for i, r in enumerate(names)]
    return {
        "action": action,
        "installation": {"id": installation_id, "app_id": app_id,
                         "account": {"login": "acme-org", "type": "Organization"}},
        "repository_selection": selection,
        "repositories_added": _items(added),
        "repositories_removed": _items(removed),
        "requester": None,
        "sender": {"login": "hikaizen", "type": "User"},
    }


async def _installation_row(conn, installation_id: int):
    return await conn.fetchrow(
        "SELECT * FROM github_installations WHERE installation_id = $1", installation_id)


async def _repo_row(conn, full_name: str):
    return await conn.fetchrow("SELECT * FROM github_repos WHERE full_name = $1", full_name)


async def test_upsert_installation_created_fills_installation_and_repos(pool):
    async with pool.acquire() as conn:
        await _seed_app(conn)
        ok = await gha.upsert_installation(
            conn, _installation_payload(repos=("acme-org/ocellio", "acme-org/moshi")))
        assert ok is True
        row = await _installation_row(conn, 101)
        assert row["account_login"] == "acme-org"
        assert row["account_type"] == "Organization"
        assert row["repository_selection"] == "selected"
        assert row["suspended_at"] is None and row["deleted_at"] is None
        repo = await _repo_row(conn, "acme-org/ocellio")
        assert repo["installation_id"] == 101 and repo["removed_at"] is None
        assert await _repo_row(conn, "acme-org/moshi") is not None
        assert await gha.installation_active(conn, 101) is True


async def test_upsert_installation_deleted_sets_deleted_at_and_removes_repos(pool):
    async with pool.acquire() as conn:
        await _seed_app(conn)
        await gha.upsert_installation(conn, _installation_payload())
        ok = await gha.upsert_installation(conn, _installation_payload(action="deleted"))
        assert ok is True
        assert (await _installation_row(conn, 101))["deleted_at"] is not None
        assert (await _repo_row(conn, "acme-org/ocellio"))["removed_at"] is not None
        assert await gha.installation_active(conn, 101) is False


async def test_upsert_installation_suspend_and_unsuspend(pool):
    async with pool.acquire() as conn:
        await _seed_app(conn)
        await gha.upsert_installation(conn, _installation_payload())
        await gha.upsert_installation(conn, _installation_payload(action="suspend"))
        assert (await _installation_row(conn, 101))["suspended_at"] is not None
        assert await gha.installation_active(conn, 101) is False
        await gha.upsert_installation(conn, _installation_payload(action="unsuspend"))
        assert (await _installation_row(conn, 101))["suspended_at"] is None
        assert await gha.installation_active(conn, 101) is True


async def test_upsert_installation_new_permissions_keeps_state(pool):
    async with pool.acquire() as conn:
        await _seed_app(conn)
        await gha.upsert_installation(conn, _installation_payload())
        await gha.upsert_installation(conn, _installation_payload(action="suspend"))
        ok = await gha.upsert_installation(
            conn, _installation_payload(action="new_permissions_accepted", selection="all"))
        assert ok is True
        row = await _installation_row(conn, 101)
        assert row["suspended_at"] is not None            # marker stays
        assert row["repository_selection"] == "all"        # fields updated


async def test_upsert_installation_wrong_app_id_is_ignored(pool):
    async with pool.acquire() as conn:
        await _seed_app(conn, app_id=4242)
        assert await gha.upsert_installation(conn, _installation_payload(app_id=9999)) is False
        assert await _installation_row(conn, 101) is None
        assert await conn.fetchval("SELECT count(*) FROM github_repos") == 0


async def test_upsert_installation_without_app_installation_or_allowlisted_action(pool):
    async with pool.acquire() as conn:
        assert await gha.upsert_installation(conn, _installation_payload()) is False  # no app
        await _seed_app(conn)
        assert await gha.upsert_installation(conn, {"action": "created"}) is False
        assert await gha.upsert_installation(
            conn, _installation_payload(action="renamed")) is False
        assert await _installation_row(conn, 101) is None


async def test_upsert_installation_invalid_selection_falls_back_to_selected(pool):
    async with pool.acquire() as conn:
        await _seed_app(conn)
        await gha.upsert_installation(conn, _installation_payload(selection="weird"))
        assert (await _installation_row(conn, 101))["repository_selection"] == "selected"


async def test_apply_installation_repositories_added_removed_readded(pool):
    async with pool.acquire() as conn:
        await _seed_app(conn)
        await gha.upsert_installation(conn, _installation_payload(repos=()))
        await gha.apply_installation_repositories(
            conn, _repositories_payload(action="added", added=("acme-org/ocellio",)))
        first = await _repo_row(conn, "acme-org/ocellio")
        assert first is not None and first["removed_at"] is None
        await gha.apply_installation_repositories(
            conn, _repositories_payload(action="removed", removed=("acme-org/ocellio",)))
        assert (await _repo_row(conn, "acme-org/ocellio"))["removed_at"] is not None
        await gha.apply_installation_repositories(
            conn, _repositories_payload(action="added", added=("acme-org/ocellio",),
                                        selection="all"))
        again = await _repo_row(conn, "acme-org/ocellio")
        assert again["removed_at"] is None
        assert again["added_at"] == first["added_at"]                    # added_at stays
        assert (await _installation_row(conn, 101))["repository_selection"] == "all"


async def test_apply_installation_repositories_removed_is_scoped_to_installation(pool):
    """A late removed event of an old installation must not clear a repo
    that another installation has carried in the meantime."""
    async with pool.acquire() as conn:
        await _seed_app(conn)
        await gha.upsert_installation(conn, _installation_payload(repos=()))
        await gha.upsert_installation(
            conn, _installation_payload(installation_id=202, login="acme-org-fork",
                                        repos=("acme-org/ocellio",)))
        await gha.apply_installation_repositories(
            conn, _repositories_payload(action="removed", installation_id=101,
                                        removed=("acme-org/ocellio",)))
        row = await _repo_row(conn, "acme-org/ocellio")
        assert row["installation_id"] == 202 and row["removed_at"] is None


async def test_apply_installation_repositories_unknown_installation_is_noop(pool):
    async with pool.acquire() as conn:
        await _seed_app(conn)
        await gha.apply_installation_repositories(
            conn, _repositories_payload(action="added", installation_id=777,
                                        added=("acme-org/ocellio",)))
        assert await _repo_row(conn, "acme-org/ocellio") is None


async def test_installation_active_unknown_is_false(pool):
    async with pool.acquire() as conn:
        assert await gha.installation_active(conn, 555) is False


async def test_touch_repo_learns_and_updates(pool):
    async with pool.acquire() as conn:
        await _seed_app(conn)
        await gha.upsert_installation(conn, _installation_payload(repos=()))
        await gha.touch_repo(conn, full_name="acme-org/diskscout", installation_id=101,
                             ref="refs/heads/main")
        row = await _repo_row(conn, "acme-org/diskscout")
        assert row["installation_id"] == 101
        assert row["last_push_ref"] == "refs/heads/main"
        assert row["last_push_at"] is not None and row["removed_at"] is None
        await conn.execute("UPDATE github_repos SET removed_at = now() WHERE full_name = $1",
                           "acme-org/diskscout")
        await gha.touch_repo(conn, full_name="acme-org/diskscout", installation_id=101,
                             ref="refs/heads/dev")
        again = await _repo_row(conn, "acme-org/diskscout")
        assert again["added_at"] == row["added_at"]
        assert again["last_push_ref"] == "refs/heads/dev"
        assert again["last_push_at"] >= row["last_push_at"]
        assert again["removed_at"] is None                   # push proves membership


async def test_touch_repo_unknown_installation_or_bad_name_is_noop(pool):
    async with pool.acquire() as conn:
        await _seed_app(conn)
        await gha.touch_repo(conn, full_name="acme-org/ghost", installation_id=999,
                             ref="refs/heads/main")
        await gha.upsert_installation(conn, _installation_payload(repos=()))
        await gha.touch_repo(conn, full_name="not a repo", installation_id=101,
                             ref="refs/heads/main")
        assert await conn.fetchval("SELECT count(*) FROM github_repos") == 0


async def test_clear_app_removes_app_installations_and_repos(pool):
    async with pool.acquire() as conn:
        await _seed_app(conn)
        await gha.upsert_installation(conn, _installation_payload())
        await gha.clear_app(conn)
        assert await gha.get_app(conn) is None
        assert await conn.fetchval("SELECT count(*) FROM github_installations") == 0
        assert await conn.fetchval("SELECT count(*) FROM github_repos") == 0


# ---------------------------------------------------------------------------
# Overviews: list_installations (foreign), owner_checklist
# ---------------------------------------------------------------------------

async def _seed_project(conn, *, repo: str | None, title: str = "P") -> str:
    """kind=project with properties.github_repo — directly via SQL (see module docstring)."""
    pid = str(uuid7())
    props = json.dumps({"github_repo": repo} if repo else {})
    await conn.execute(
        "INSERT INTO nodes (id, kind, title, body, properties, context, status, last_event_seq)"
        " VALUES ($1::uuid,'project',$2,'',$3::jsonb,'dev','active',0)", pid, title, props)
    return pid


async def test_list_installations_counts_and_marks_foreign(pool):
    async with pool.acquire() as conn:
        await _seed_app(conn)
        await _seed_project(conn, repo="https://github.com/Acme-Org/ocellio.git")
        await gha.upsert_installation(
            conn, _installation_payload(installation_id=101, login="acme-org",
                                        repos=("acme-org/ocellio", "acme-org/moshi")))
        await gha.upsert_installation(
            conn, _installation_payload(installation_id=202, login="stranger",
                                        account_type="User", selection="all", repos=()))
        await gha.upsert_installation(
            conn, _installation_payload(installation_id=303, login="umbrella-org",
                                        repos=("umbrella-org/api",)))
        await gha.upsert_installation(
            conn, _installation_payload(action="deleted", installation_id=303,
                                        login="umbrella-org", repos=()))
        rows = await gha.list_installations(conn)
    by_id = {r["installation_id"]: r for r in rows}
    assert set(by_id) == {101, 202, 303}
    assert by_id[101]["account_login"] == "acme-org"
    assert by_id[101]["account_type"] == "Organization"
    assert by_id[101]["repository_selection"] == "selected"
    assert by_id[101]["repo_count"] == 2
    assert by_id[101]["active"] is True
    assert by_id[101]["foreign"] is False                  # owner comparison case-insensitive
    assert by_id[101]["created_at"] is not None
    assert by_id[202]["foreign"] is True
    assert by_id[202]["repo_count"] == 0
    assert by_id[202]["repository_selection"] == "all"
    assert by_id[303]["active"] is False
    assert by_id[303]["repo_count"] == 0                  # removed_at set → not counted


async def test_owner_checklist_from_project_repos(pool):
    async with pool.acquire() as conn:
        await _seed_app(conn)
        await _seed_project(conn, repo="acme-org/ocellio")
        await _seed_project(conn, repo="git@github.com:acme-org/moshi.git")
        await _seed_project(conn, repo="umbrella-org/api")
        await _seed_project(conn, repo=None)
        await _seed_project(conn, repo="owner-only")                       # invalid → ignored
        inactive = await _seed_project(conn, repo="archived/repo")
        await conn.execute("UPDATE nodes SET status='archived' WHERE id=$1::uuid", inactive)
        await gha.upsert_installation(
            conn, _installation_payload(installation_id=101, login="Acme-Org",
                                        repos=("acme-org/ocellio", "acme-org/moshi",
                                               "acme-org/diskscout")))
        rows = await gha.owner_checklist(conn)
    assert [r["owner"] for r in rows] == ["acme-org", "umbrella-org"]
    assert rows[0] == {"owner": "acme-org", "installed": True, "repo_count": 3,
                       "install_url": "https://github.com/apps/ocellio-one/installations/new"}
    assert rows[1] == {"owner": "umbrella-org", "installed": False, "repo_count": 0,
                       "install_url": "https://github.com/apps/ocellio-one/installations/new"}


async def test_owner_checklist_without_app_or_projects(pool):
    async with pool.acquire() as conn:
        assert await gha.owner_checklist(conn) == []
        await _seed_project(conn, repo="acme-org/ocellio")
        rows = await gha.owner_checklist(conn)
    assert rows == [{"owner": "acme-org", "installed": False, "repo_count": 0,
                     "install_url": None}]


async def test_owner_checklist_ignores_suspended_installation(pool):
    async with pool.acquire() as conn:
        await _seed_app(conn)
        await _seed_project(conn, repo="acme-org/ocellio")
        await gha.upsert_installation(conn, _installation_payload())
        await gha.upsert_installation(conn, _installation_payload(action="suspend"))
        rows = await gha.owner_checklist(conn)
    assert rows[0]["installed"] is False and rows[0]["repo_count"] == 0
