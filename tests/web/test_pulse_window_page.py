"""Pulse a38: /pulse shows a notice in the footer when the event
limit of the resolution kicks in (facets.truncated) — otherwise not."""
from __future__ import annotations

from functools import partial

import pytest

from ocellio.web import pulse as pulse_page
from ocellio.web import pulse_data

_HINT = "Zeitfenster gekürzt"


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_pulse_page_shows_truncation_hint_only_when_cut(
        client_factory, seed_user, mint_session, seed_node, seed_event, monkeypatch):
    uid = await seed_user()
    sid = await mint_session(uid)
    for i in range(3):
        await seed_event(await seed_node(kind="task", title=f"Task {i}"),
                         event_type="node_created", actor="a1", source="agent")
    async with client_factory(cookies={"ocellio_session": sid}) as c:
        r_full = await c.get("/pulse")
        # pulse.py calls resolve_events(conn) without a limit → force it small here.
        monkeypatch.setattr(pulse_page, "resolve_events",
                            partial(pulse_data.resolve_events, limit=2))
        r_cut = await c.get("/pulse")
    assert r_full.status_code == 200 and r_cut.status_code == 200
    assert _HINT not in r_full.text
    assert _HINT in r_cut.text
