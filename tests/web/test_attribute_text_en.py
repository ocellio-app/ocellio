"""Property labels in the English default (task 06b09311)."""
from ocellio.web.attribute_text import rows


def test_known_key_label_and_bool_in_english():
    assert rows({"priority": "high"}) == [{"label": "Priority", "value": "high", "raw": False}]
    assert rows({"is_milestone": True})[0]["value"] == "Yes"
    assert rows({"wobble": "1"})[0]["label"] == "wobble"
