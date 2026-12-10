"""Settings → About (task 06b1aa53; owner 2026-12-10: "eine "About" section wo
die aktuelle version + health + status + overviews über das System und den
zustand einsehbar ist"; package "dann weiter mit dem rest": for everyone,
details only for admins, as in the mockup)."""
import json

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.db.migration_guard import _REQUESTS_DDL
from ocellio.settings import settings
from ocellio.version import app_version
from ocellio.web.about_data import SOURCE_URL
from ocellio.web.about_page import _overall

FAKE_SECRET = "about-test-not-a-real-key-7f3e"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    # No embedding service in the tests; a mail key the page must never show.
    monkeypatch.setattr(settings, "stub_sidecar", True)
    monkeypatch.setattr(settings, "postal_url", "https://mail.example.test")
    monkeypatch.setattr(settings, "postal_api_key", FAKE_SECRET)
    monkeypatch.setattr(settings, "mail_from", "ocellio <noreply@example.test>")


async def _get(client_factory, seed_user, mint_session, path, *, admin):
    tok = await mint_session(await seed_user(is_admin=admin))
    async with client_factory({COOKIE_NAME: tok}) as c:
        return await c.get(path)


@pytest.mark.asyncio
async def test_member_sees_version_and_source_only(client_factory, seed_user, mint_session):
    r = await _get(client_factory, seed_user, mint_session, "/settings/about", admin=False)
    assert r.status_code == 200
    html = r.text
    assert f"ocellio v{app_version()}" in html
    assert f'href="{SOURCE_URL}"' in html and "AGPL-3.0" in html
    assert "Details about the system are shown to admins." in html
    for admin_only in ("Health", "Runtime", "about.json", "MCP endpoint", "Up since"):
        assert admin_only not in html, admin_only
    assert 'href="/settings/about" aria-current="page"' in html


@pytest.mark.asyncio
async def test_admin_sees_health_graph_access_runtime(client_factory, seed_user, mint_session):
    r = await _get(client_factory, seed_user, mint_session, "/settings/about", admin=True)
    assert r.status_code == 200
    html = r.text
    for card in ("<h2>Health</h2>", "<h2>Graph</h2>", "<h2>Access</h2>", "<h2>Runtime</h2>"):
        assert card in html, card
    assert "All systems normal" in html
    assert "built-in stub, no embedding service" in html
    assert '<span class="ab-st ok">configured</span>' in html        # mail, by state only
    assert 'data-copy-url="/settings/about.json"' in html and "about.js" in html
    assert FAKE_SECRET not in html


@pytest.mark.asyncio
async def test_diagnostics_json_is_admin_only_and_has_no_secrets(
        client_factory, seed_user, mint_session):
    member = await _get(client_factory, seed_user, mint_session, "/settings/about.json",
                        admin=False)
    assert member.status_code == 403
    r = await _get(client_factory, seed_user, mint_session, "/settings/about.json", admin=True)
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
    body = json.loads(r.text)
    assert body["about"]["version"] == app_version()
    assert body["about"]["source_url"] == SOURCE_URL
    assert set(body) == {"about", "health", "graph", "access", "runtime"}
    assert body["health"]["mail"] is True and body["health"]["issuer"] in ("on", "off", "error")
    assert body["access"]["people"] >= 1 and body["access"]["admins"] >= 1
    assert FAKE_SECRET not in r.text


@pytest.mark.asyncio
async def test_signed_out_goes_to_login(client_factory):
    async with client_factory() as c:
        r = await c.get("/settings/about")
        j = await c.get("/settings/about.json")
    assert r.status_code in (302, 303) and "/login" in r.headers["location"]
    assert j.status_code in (302, 303, 401)


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_page_is_translated(client_factory, seed_user, mint_session):
    r = await _get(client_factory, seed_user, mint_session, "/settings/about", admin=True)
    assert "<h2>Zustand</h2>" in r.text and "Alles in Ordnung" in r.text
    assert "Quellcode" in r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("age_hours,ok,expected,state", [
    (1, True, "last run · ", "All systems normal"),
    (30, True, "no run for more than a day · last ", "Needs attention"),
    (1, False, "last run failed · ", "Needs attention"),
])
async def test_backup_shows_the_last_reported_run(client_factory, seed_user, mint_session, pool,
                                                  age_hours, ok, expected, state):
    async with pool.acquire() as conn:
        await conn.execute(_REQUESTS_DDL)       # the app creates it on every start
        await conn.execute(
            "INSERT INTO _backup_requests (id, reason, requested_at, finished_at, ok) VALUES "
            "(gen_random_uuid(), 'scheduled', now() - make_interval(hours => $1), "
            " now() - make_interval(hours => $1), $2)", age_hours, ok)
    r = await _get(client_factory, seed_user, mint_session, "/settings/about", admin=True)
    assert expected in r.text and state in r.text


def _info(**health):
    base = {"sidecar_ok": True, "backup_ok": True, "backup_stale": False, "issuer": "off"}
    return {"health": {**base, **health}}


@pytest.mark.parametrize("health,state", [
    ({}, "ok"),
    ({"sidecar_ok": None, "backup_ok": None}, "ok"),     # stub, no backup yet: fine
    ({"sidecar_ok": False}, "warn"),
    ({"backup_ok": False}, "warn"),
    ({"backup_stale": True}, "warn"),
    ({"issuer": "error"}, "warn"),
])
def test_overall_state(health, state):
    assert _overall(_info(**health))[0] == state
    assert _overall(None)[0] == "ok"
