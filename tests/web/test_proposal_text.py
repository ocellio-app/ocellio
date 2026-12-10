"""Unit tests for the S5-P2 German plain-text proposal explainer — pure, no DB."""
import pytest
from ocellio.web.proposal_text import GROUP_INFO, conf_pct, explain


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin German wording (task 06b09311); English is covered by the catalog."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)



def _targets(*pairs):
    """[{"id","title","status"}] from (id, title) pairs, status irrelevant here."""
    return [{"id": i, "title": t, "status": "active"} for i, t in pairs]


def test_conf_pct_rounds_to_percent():
    assert conf_pct({"confidence": 0.972}) == 97
    assert conf_pct({"confidence": 0.5}) == 50
    assert conf_pct({}) == 0


def test_group_info_known_types():
    """GROUP_INFO holds English keys; the German text comes from the catalog."""
    from ocellio.web.i18n import gettext
    assert GROUP_INFO["merge"] == (
        "Merge", "The newer entry goes into the older one; nothing is lost, reversible.")
    assert [gettext(t) for t in GROUP_INFO["merge"]] == [
        "Zusammenführen",
        "Der neuere Eintrag geht im älteren auf — nichts geht verloren, umkehrbar."]
    assert [gettext(t) for t in GROUP_INFO["link"]] == [
        "Verknüpfen",
        "Erzeugt eine schwache ,mentions'-Verbindung — jederzeit umkehrbar."]
    assert [gettext(t) for t in GROUP_INFO["promote"]] == [
        "Art etablieren",
        "Macht eine beobachtete Art offiziell — ändert nur die Registry, keine Einträge."]


def test_group_info_fallback_for_unknown_action_type():
    assert GROUP_INFO.get("mystery", ("mystery", "")) == ("mystery", "")


def test_explain_merge_uses_payload_into_from_via_target_ids():
    # into_id is the OLDER node (merge target, survives), from_id the NEWER node
    # (merged away) — consolidation.py always submits target_refs=[into_id, from_id],
    # and _attach_targets preserves that order into prop["targets"].
    prop = {
        "action_type": "merge",
        "confidence": 0.925,
        "payload": {"into_id": "id-a", "from_id": "id-b"},
        "targets": _targets(("id-a", "Alpha Report"), ("id-b", "Alpha Report (dup)")),
    }
    assert explain(prop) == (
        "‚Alpha Report (dup)' scheint dasselbe wie ‚Alpha Report' zu sein (92 % sicher).")


def test_explain_merge_falls_back_to_positional_targets_without_payload_ids():
    prop = {
        "action_type": "merge",
        "confidence": 0.5,
        "payload": {},
        "targets": _targets(("id-a", "Older Node"), ("id-b", "Newer Node")),
    }
    assert explain(prop) == "‚Newer Node' scheint dasselbe wie ‚Older Node' zu sein (50 % sicher)."


def test_explain_link():
    prop = {
        "action_type": "link",
        "confidence": 0.81,
        "payload": {},
        "targets": _targets(("id-a", "Roadmap 2026"), ("id-b", "Q3 Planning")),
    }
    assert explain(prop) == "‚Roadmap 2026' und ‚Q3 Planning' hängen inhaltlich zusammen (81 %)."


def test_explain_promote():
    prop = {
        "action_type": "promote",
        "confidence": 0.6,
        "payload": {"scope": "kind", "name": "idea", "from_status": "emerging",
                    "to_status": "established", "observed_count": 12},
    }
    assert explain(prop) == "Die Art ‚idea' wurde 12× genutzt und kann offiziell werden."


def test_explain_promote_relation_says_beziehung():
    # scope='relation' promotes an edge label → "Die Beziehung …", not "Die Art …".
    prop = {
        "action_type": "promote",
        "confidence": 0.6,
        "payload": {"scope": "relation", "name": "depends_on", "from_status": "emerging",
                    "to_status": "established", "observed_count": 15},
    }
    assert explain(prop) == (
        "Die Beziehung ‚depends_on' wurde 15× genutzt und kann offiziell werden.")


def test_explain_unknown_action_type_returns_raw_rationale():
    prop = {"action_type": "mystery", "confidence": 0.4,
            "rationale": "raw rationale text from the mechanic"}
    assert explain(prop) == "raw rationale text from the mechanic"


def test_explain_missing_targets_uses_unknown_placeholder():
    prop = {"action_type": "merge", "confidence": 0.7, "payload": {}, "targets": []}
    assert explain(prop) == "‚(unbekannt)' scheint dasselbe wie ‚(unbekannt)' zu sein (70 % sicher)."

    link_prop = {"action_type": "link", "confidence": 0.7, "payload": {}}
    assert explain(link_prop) == "‚(unbekannt)' und ‚(unbekannt)' hängen inhaltlich zusammen (70 %)."


def test_explain_merge_missing_one_target_title_falls_back_partially():
    # payload ids present but only one resolves in targets (e.g. a node deleted since).
    prop = {
        "action_type": "merge",
        "confidence": 0.88,
        "payload": {"into_id": "id-a", "from_id": "id-missing"},
        "targets": _targets(("id-a", "Kept Node")),
    }
    assert explain(prop) == "‚(unbekannt)' scheint dasselbe wie ‚Kept Node' zu sein (88 % sicher)."
