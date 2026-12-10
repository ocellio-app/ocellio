"""Pulse v3 a41 (spec §5.1 no. 2 and right column): new-since-you counters with
targets and sublines, number 0 without a link; decisions for admins only;
block "Between projects" from the same cross source as counter 2."""
from __future__ import annotations

import pytest

from datetime import datetime, timedelta, timezone

from ocellio.web.pulse_side import between_rows, counters, int_text, proposal_short


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin German wording (task 06b09311); English is covered by the catalog."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)


UTC = timezone.utc
NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
START = NOW - timedelta(days=2)


def _news(**kw) -> dict:
    base = {"since": START, "entities": 0, "entity_projects": 0, "cross_edges": 0,
            "cross_pairs": [], "commits": 0, "commit_top": None, "per_project": {}}
    base.update(kw)
    return base


def _cross(i: int, *, days_ago: float, a: str = "PA", b: str = "PB") -> dict:
    return {"id": f"e{i}", "label": "mentions", "rel": "vor 1 Std",
            "created_at": NOW - timedelta(days=days_ago),
            "src": {"id": f"s{i}", "title": f"Quelle {i}", "project_id": a,
                    "project_title": a.lower(), "pj_idx": 1},
            "dst": {"id": f"d{i}", "title": f"Ziel {i}", "project_id": b,
                    "project_title": b.lower(), "pj_idx": 2}}


def test_counters_member_sees_three_admin_four():
    member = counters(_news(), proposals=None)
    admin = counters(_news(), proposals={"merge": 0})
    assert [c["key"] for c in member] == ["entities", "cross", "commits"]
    assert [c["key"] for c in admin] == ["entities", "cross", "commits", "decisions"]


def test_zero_counter_keeps_its_card_without_link():
    c = counters(_news(), proposals=None)
    assert all(x["n"] == 0 and x["href"] is None and x["is_zero"] for x in c)


@pytest.mark.german_ui
def test_counter_targets_and_sub_lines():
    news = _news(entities=12, entity_projects=3, cross_edges=3,
                 cross_pairs=[("ocellio", "plexus"), ("ocellio", "CISO")], commits=5,
                 commit_top={"project_id": "p-1", "project_title": "ocellio",
                             "branch": "main"})
    c = {x["key"]: x for x in counters(news, proposals={"merge": 3, "promote": 2, "link": 2},
                                       cross_top={"id": "p-9", "title": "plexus", "n": 2})}
    assert (c["entities"]["n"], c["entities"]["href"]) == (12, "/entities?seit=besuch")
    assert c["entities"]["sub"] == "in 3 Projekten"
    assert c["cross"]["href"] == "/projects/p-9?kanten=cross#kanten"   # Explorer (a43)
    # Subline names target and number there (acceptance a43), without a target the pairs.
    assert c["cross"]["sub"] == "davon 2 bei plexus"
    assert counters(news, proposals=None)[1]["sub"] == "ocellio ⇄ plexus · ocellio ⇄ CISO"
    assert c["commits"]["href"] == "/pulse?projekt=p-1&typ=pushed#verlauf"
    assert c["commits"]["sub"] == "ocellio · main"
    assert c["commits"]["pj_idx"] is not None
    assert (c["decisions"]["n"], c["decisions"]["href"]) == (7, "/proposals")
    assert c["decisions"]["sub"] == "3 Merge · 2 Promotion · 2 Link"


def test_entity_sub_line_singular():
    c = counters(_news(entities=1, entity_projects=1), proposals=None)
    assert c[0]["sub"] == "in 1 Projekt"


def test_between_block_only_new_edges_max_five():
    rows = [_cross(i, days_ago=0.1 * (i + 1)) for i in range(7)]
    rows.append(_cross(9, days_ago=3))                       # before the start of the window
    out = between_rows(rows, start=START)
    assert [r["id"] for r in out] == [f"e{i}" for i in range(5)]



def test_proposal_short_texts():
    merge = {"action_type": "merge", "payload": {"into_id": "i", "from_id": "f"},
             "targets": [{"id": "i", "title": "Event-Trigger"},
                         {"id": "f", "title": "Curator Trigger"}]}
    assert proposal_short(merge) == "Merge: Curator Trigger ⇥ Event-Trigger"
    promote = {"action_type": "promote", "payload": {"name": "Puls v2.2"}, "targets": []}
    assert proposal_short(promote) == "Promotion: Puls v2.2"
    link = {"action_type": "link", "payload": {},
            "targets": [{"id": "a", "title": "STRIDE"}, {"id": "b", "title": "Threat Model"}]}
    assert proposal_short(link) == "Link: STRIDE ↔ Threat Model"


def test_german_thousands():
    assert int_text(1038) == "1.038" and int_text(7) == "7"
