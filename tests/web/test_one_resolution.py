"""DRY contract v2.1 / plan A3: one event resolution per request. project_rows
accepts an existing resolution (``resolved=``) instead of resolving a second
time via pulse_feed — prerequisite for the pulse tiles (a41), which
feed feed, counters and tiles from the same pass."""
from __future__ import annotations

import pytest

from ocellio.web import pulse as pulse_page
from ocellio.web import pulse_data
from ocellio.web.project_data import project_rows


@pytest.fixture
def resolve_spy(monkeypatch):
    """Counts resolve_events calls across all import names (pulse.py imports
    the function directly, pulse_feed/feed_facets call the module global)."""
    calls: list[int] = []
    real = pulse_data.resolve_events

    async def spy(*a, **kw):
        calls.append(1)
        return await real(*a, **kw)

    monkeypatch.setattr(pulse_data, "resolve_events", spy)
    monkeypatch.setattr(pulse_page, "resolve_events", spy)
    return calls


async def _project_with_activity(seed_node, seed_edge, seed_event) -> str:
    proj = await seed_node(kind="project", title="Alpha")
    doc = await seed_node(kind="document", title="Doku X")
    await seed_edge(doc, proj, label="part_of")
    await seed_event(doc, event_type="node_created", actor="a1")
    return proj


@pytest.mark.asyncio
async def test_project_rows_reuses_a_passed_resolution(
        pool, seed_node, seed_edge, seed_event, resolve_spy):
    await _project_with_activity(seed_node, seed_edge, seed_event)
    async with pool.acquire() as conn:
        own = await project_rows(conn)
        assert len(resolve_spy) == 1                    # without resolved: resolve itself
        resolved = await pulse_data.resolve_events(conn)
        resolve_spy.clear()
        shared = await project_rows(conn, resolved=resolved)
    assert resolve_spy == []                            # with resolved: no second one
    assert [r["last_line"] for r in shared] == [r["last_line"] for r in own]
    assert any(r["last_line"] and "Doku X" in r["last_line"] for r in shared)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/pulse", "/projects", "/projects/{proj}"])
async def test_each_page_resolves_events_exactly_once(
        path, client_factory, seed_user, mint_session, seed_node, seed_edge,
        seed_event, resolve_spy):
    proj = await _project_with_activity(seed_node, seed_edge, seed_event)
    sid = await mint_session(await seed_user(is_admin=True))
    async with client_factory(cookies={"ocellio_session": sid}) as c:
        r = await c.get(path.format(proj=proj))
    assert r.status_code == 200
    assert len(resolve_spy) == 1
