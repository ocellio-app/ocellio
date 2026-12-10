"""Mobile bug entity page (ADR addendum 06abbdf3 point 6, with a41): the history
showed the raw actor UUID in a non-wrapping line — at 390 px 60 px
of horizontal scrolling. Actors are resolved as in the pulse (user name, ACTOR_LABEL),
and the meta line may wrap."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

import ocellio.web

_ENTITY_CSS = Path(ocellio.web.__file__).parent / "static" / "entity.css"


@pytest.mark.asyncio
async def test_history_names_the_actor_instead_of_its_uuid(
        client_factory, seed_user, mint_session, seed_node, seed_event):
    uid = await seed_user()
    node = await seed_node(title="Verlaufsnotiz")
    await seed_event(node, event_type="node_created", actor=uid)
    await seed_event(node, event_type="node_updated", actor="github")
    await seed_event(node, event_type="node_updated", actor="laptop-agent")
    async with client_factory(cookies={"ocellio_session": await mint_session(uid)}) as c:
        r = await c.get(f"/entities/{node}")
    assert r.status_code == 200
    metas = re.findall(r'<span class="hist-meta">(.*?)</span>', r.text, re.S)
    assert len(metas) == 3
    assert metas[0].startswith("laptop-agent")               # unknown: raw as in the pulse
    assert metas[1].startswith("GitHub")                 # ACTOR_LABEL
    assert metas[2].startswith("Human")                  # user name instead of UUID
    assert uid not in r.text.split('id="history"', 1)[1]


def test_history_meta_line_may_wrap():
    css = _ENTITY_CSS.read_text(encoding="utf-8")
    rule = re.search(r"\.hist-meta\s*\{([^}]*)\}", css)
    assert rule and "nowrap" not in rule.group(1)
    row = re.search(r"\.hist-row\s*\{([^}]*)\}", css)
    assert row and "flex-wrap: wrap" in row.group(1)
