"""S5-C task 5: deterministic translator for entity attributes.

attribute_text.rows() replaces the raw JSON `<pre>` dump on the entity page
with German label/value rows. Pure formatting, no DB access — the same
test ethics as proposal_text.py (shape alone determines the output).
"""
from __future__ import annotations

import pytest

from ocellio.web.attribute_text import LABELS, rows


@pytest.fixture(autouse=True)
def _german_ui():
    """These tests pin the German labels (task 06b09311: English keys,
    translated on use); test_attribute_text_en covers the default."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)


def test_known_key_translated_and_not_raw():
    r = rows({"priority": "high"})
    assert r == [{"label": "Priorität", "value": "high", "raw": False}]


def test_all_briefed_labels_present():
    for key in ("status", "priority", "bucket", "owner", "version",
                "adr_date", "deadline", "url", "document_type", "github_repo"):
        assert key in LABELS and LABELS[key]


def test_unknown_key_is_raw_row_with_verbatim_key():
    r = rows({"wobble": "42"})
    assert r == [{"label": "wobble", "value": "42", "raw": True}]


def test_list_value_joined_with_middot():
    r = rows({"trigger_phrases": ["5 Whys", "Root Cause"]})
    assert r[0]["value"] == "5 Whys · Root Cause"


def test_empty_list_is_dash():
    assert rows({"owner": []})[0]["value"] == "—"


def test_none_value_is_dash():
    assert rows({"owner": None})[0]["value"] == "—"


def test_bool_is_german():
    assert rows({"is_milestone": True})[0]["value"] == "Ja"
    assert rows({"is_milestone": False})[0]["value"] == "Nein"


def test_insertion_order_preserved():
    r = rows({"priority": "high", "zeta": "1", "status": "active"})
    assert [row["label"] for row in r] == ["Priorität", "zeta", "Status"]


def test_str_input_is_parsed():
    assert rows('{"priority": "low"}') == [
        {"label": "Priorität", "value": "low", "raw": False}]


def test_garbage_and_non_dict_inputs_are_empty():
    assert rows(None) == []
    assert rows("not json") == []
    assert rows("[1, 2]") == []


def test_dict_value_flattened_readably():
    r = rows({"meta": {"a": 1, "b": 2}})
    assert r[0]["raw"] is True
    assert r[0]["value"] == "a: 1 · b: 2"


def test_pm_agent_vocabulary_gets_german_labels():
    out = {r["label"]: r for r in rows(
        {"effort": "S", "category": "bug", "reopen_count": 1, "outcome": "x",
         "closed_at": "2026-08-14", "closed_by": "pm", "review_note": "ok",
         "source": "chat", "stakeholders": ["owner"]})}
    for label in ("Aufwand", "Kategorie", "Reopens", "Ergebnis",
                  "Abgeschlossen am", "Abgeschlossen von", "Review-Notiz",
                  "Quelle", "Beteiligte"):
        assert label in out and not out[label]["raw"]
