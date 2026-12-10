"""Edge explorer (a43 review): the relation column is 96 px wide, labels from
about 14 characters („implemented_by_component") end in an ellipsis — the
full label is therefore in the title (a41 lesson: no truncated text without a
tooltip)."""
from __future__ import annotations

import pytest

from ocellio.auth.sessions import COOKIE_NAME


@pytest.mark.asyncio
async def test_relation_label_carries_the_full_label_as_title(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    p = await seed_node(kind="project", title="Alpha")
    p1 = await seed_node(kind="task", title="p1")
    x = await seed_node(kind="note", title="x")
    await seed_edge(p1, p, label="part_of")
    await seed_edge(p1, x, label="implemented_by_component")
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get(f"/projects/{p}")
    assert ('<span class="rel-label" title="implemented_by_component">'
            'implemented_by_component</span>') in r.text
