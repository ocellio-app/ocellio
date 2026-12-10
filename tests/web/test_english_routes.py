"""English routes (task 06b09311, owner 2026-11-27: "English + redirect").

The old German project paths answer 301 to the English ones, query string
included, so bookmarks and links inside existing entries keep working.
"""
from __future__ import annotations

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize("old,new", [
    ("/projekte", "/projects"),
    ("/projekte?sort=name", "/projects?sort=name"),
    ("/projekte/0190a1b2-0000-7000-8000-000000000001",
     "/projects/0190a1b2-0000-7000-8000-000000000001"),
    ("/projekte/0190a1b2-0000-7000-8000-000000000001?kanten=cross",
     "/projects/0190a1b2-0000-7000-8000-000000000001?kanten=cross"),
    ("/projekte/0190a1b2-0000-7000-8000-000000000001/board",
     "/projects/0190a1b2-0000-7000-8000-000000000001/board"),
])
async def test_old_project_paths_redirect_permanently(client_factory, old, new):
    async with client_factory() as client:
        r = await client.get(old)
    assert r.status_code == 301
    assert r.headers["location"] == new


@pytest.mark.asyncio
async def test_redirect_does_not_leave_the_site(client_factory):
    async with client_factory() as client:
        r = await client.get("/projekte/%2F%2Fevil.example")
    # An encoded slash matches no route (404) or stays a local path; never off-site.
    assert r.status_code in (301, 404)
    if r.status_code == 301:
        assert r.headers["location"].startswith("/projects/")
        assert not r.headers["location"].startswith("//")
