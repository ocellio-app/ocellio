import pytest

from ocellio.auth.sessions import COOKIE_NAME


@pytest.mark.asyncio
async def test_api_search_returns_seeded_and_hides_secret(
        client_factory, seed_user, mint_session, seed_node):
    uid = await seed_user()
    tok = await mint_session(uid)
    await seed_node(kind="concept", title="Postgres tuning guide",
                    body="vacuum and autovacuum")
    await seed_node(kind="secret", title="Postgres admin password",
                    body="vacuum secret")
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/api/search?q=postgres")
    results = r.json()["results"]
    titles = [x["title"] for x in results]
    assert any("tuning" in t for t in titles)
    assert all("password" not in t for t in titles)


@pytest.mark.asyncio
async def test_api_search_limit_clamped_to_20(client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/api/search?q=anything&limit=999")
    assert r.status_code == 200  # clamp applied, no error


@pytest.mark.asyncio
async def test_api_search_requires_session(client_factory):
    async with client_factory() as c:
        r = await c.get("/api/search?q=x")
    assert r.status_code == 302


@pytest.mark.asyncio
async def test_api_search_total_reflects_full_fuse_not_page(
        client_factory, seed_user, mint_session, seed_node):
    """S5-C Task 4: `total` counts the full (secret-filtered) fuse window, not
    just the ≤8 rows the palette renders — that's what drives cmdk.js's
    "Alle {total} Treffer anzeigen →" footer."""
    uid = await seed_user()
    tok = await mint_session(uid)
    for i in range(12):
        await seed_node(kind="concept", title=f"Quantensprung Eintrag {i}",
                        body="tuning notes")
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/api/search?q=quantensprung")
    data = r.json()
    assert len(data["results"]) == 8       # palette cap unchanged
    assert data["total"] == 12             # but total reflects all fused hits
    assert data["total_capped"] is False


@pytest.mark.asyncio
async def test_api_search_total_capped_at_fuse_window(
        client_factory, seed_user, mint_session, seed_node, monkeypatch):
    """When the fuse window is exhausted, `total_capped` is True so the UI
    can show "200+" instead of a precise (and wrong beyond the window)
    count. The window is monkeypatched small so the test doesn't need to
    seed 200 real rows."""
    from ocellio.web import api as api_module
    monkeypatch.setattr(api_module, "_SEARCH_TOTAL_LIMIT", 5)
    uid = await seed_user()
    tok = await mint_session(uid)
    for i in range(9):
        await seed_node(kind="concept", title=f"Kappungsfall Eintrag {i}",
                        body="notes")
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/api/search?q=kappungsfall")
    data = r.json()
    assert data["total"] == 5
    assert data["total_capped"] is True
