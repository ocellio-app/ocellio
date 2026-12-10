"""Review a41 (high): the neighbours' cross badge in the feed expander follows
the server's ADR N5 verdict — ``cross_to_focus`` from the ego mode of
/api/graph — and never compares display projects in the browser (a neighbour
in two projects shows only one of them).

The test rewrites the ego payloads the expander fetches: every node except
the focus gets a foreign display project, and exactly one shown neighbour per
entry is marked cross. Only a client that reads ``cross_to_focus`` shows
exactly one badge per entry; the old display-project comparison badged all.
"""
from __future__ import annotations

import re

from e2e_stack import page_problems

FOREIGN = "ffffffff-ffff-4fff-8fff-ffffffffffff"
FOREIGN_TITLE = "Fremdprojekt"


def _shown_neighbours(data: dict) -> list[str]:
    """Neighbours feedx.js turns into chips: edges at the focus, without the
    structural part_of edge to a project."""
    focus = data["meta"]["focus"]
    nodes = {n["id"]: n for n in data["nodes"]}
    out = []
    for e in data["edges"]:
        other = (e["target"] if e["source"] == focus
                 else e["source"] if e["target"] == focus else None)
        peer = nodes.get(other)
        if peer is None or (e["relation"] == "part_of" and peer["kind"] == "project"):
            continue
        out.append(peer["id"])
    return out


def _rewrite(route):
    resp = route.fetch()
    data = resp.json()
    shown = _shown_neighbours(data)
    for n in data["nodes"]:
        n["cross_to_focus"] = bool(shown) and n["id"] == shown[-1]
        if n["id"] != data["meta"]["focus"]:
            n["project_id"], n["pj_idx"] = FOREIGN, 0
    data["meta"]["projects"].append({"id": FOREIGN, "title": FOREIGN_TITLE, "pj_idx": 0,
                                     "has_new": False, "node_count": 0})
    route.fulfill(response=resp, json=data)


def test_cross_badge_reads_the_server_verdict(open_page, demo_stack):
    page, watch = open_page()
    page.route(re.compile(r"/api/graph\?focus="), _rewrite)
    page.goto("/pulse", wait_until="networkidle")
    rows = page.locator("#verlauf details.feed-x")
    checked = 0
    for i in range(min(6, rows.count())):
        rows.nth(i).locator("summary").click()
        for box in rows.nth(i).locator("[data-nb-for]").all():
            page.wait_for_function(
                "el => ['done', 'error'].includes(el.getAttribute('data-nb-state'))",
                arg=box.element_handle(), timeout=10_000)
            assert box.get_attribute("data-nb-state") == "done"
            chips = box.locator(".nb-chip")
            if not chips.count():
                continue
            badges = box.locator(".xbadge")
            assert badges.count() == 1, box.inner_text()
            assert badges.first.inner_text() == f"⇄ {FOREIGN_TITLE}"
            # Cross neighbours come first (Spec §1: the "important" links).
            assert chips.first.locator(".xbadge").count() == 1
            checked += 1
    assert checked >= 2
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []
