"""Secret guardrail where the one demo secret actually has neighbours (Release T
review): its own project (Edge gateway) and the config that depends on it.

The page smoke visits the Puls hub; the secret lives elsewhere, so a leak in
the project feed, the project page or the ego graph of its neighbour would
slip through there. page_problems looks for the full title, its first words
(a truncated title) and the secret's id (a link) in the DOM and in every
same-origin HTML/JSON response.
"""
from __future__ import annotations

import pytest

from e2e_stack import page_problems, secret_needles

WIDTHS = (390, 1440)


def _paths(s) -> dict[str, str]:
    return {
        "projekt": f"/projects/{s.secret_project_id}",
        "board": f"/projects/{s.secret_project_id}/board",
        "nachbar": f"/entities/{s.secret_neighbor_id}",
        "puls": f"/pulse?projekt={s.secret_project_id}",
        "graph": f"/graph?focus={s.secret_neighbor_id}&depth=2",
    }


@pytest.mark.parametrize("width", WIDTHS)
@pytest.mark.parametrize("name", ["projekt", "board", "nachbar", "puls", "graph"])
def test_secret_never_shows_next_to_its_neighbours(open_page, demo_stack, name, width):
    page, watch = open_page(width=width)
    resp = page.goto(_paths(demo_stack.summary)[name], wait_until="networkidle")
    assert resp is not None and resp.status == 200
    assert page_problems(page, watch, demo_stack.summary, width=width,
                         overflow=False) == []


def test_ego_graph_of_the_neighbour_is_loaded_without_the_secret(open_page, demo_stack):
    """The focus request really ran and holds the neighbour — the secret is
    one hop away, so this is where a guardrail gap would show first."""
    s = demo_stack.summary
    page, watch = open_page()
    with page.expect_response(lambda r: "/api/graph?" in r.url
                              and f"focus={s.secret_neighbor_id}" in r.url) as info:
        page.goto(f"/graph?focus={s.secret_neighbor_id}&depth=1",
                  wait_until="domcontentloaded")
    payload = info.value.json()
    ids = {n["id"] for n in payload["nodes"]}
    assert s.secret_neighbor_id in ids and s.secret_id not in ids
    assert page_problems(page, watch, s, width=1440) == []


def test_the_needles_are_found_where_the_secret_legitimately_shows(open_page, demo_stack):
    """Control: an admin may open the secret itself (body redacted). There
    page_problems must fire on title, prefix and id — else the check above
    would be blind (wrong id in the summary, prefix never rendered …)."""
    s = demo_stack.summary
    page, watch = open_page()
    resp = page.goto(f"/entities/{s.secret_id}", wait_until="networkidle")
    assert resp is not None and resp.status == 200
    problems = page_problems(page, watch, s, width=1440)
    for label in secret_needles(s):
        assert any(p.startswith(f"secret {label} in ") for p in problems), (label, problems)
