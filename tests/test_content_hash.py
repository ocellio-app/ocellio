from ocellio.embed.hashing import content_hash


def test_same_content_same_hash():
    a = content_hash("Title", "Body", {"x": 1, "y": 2})
    b = content_hash("Title", "Body", {"y": 2, "x": 1})   # key order irrelevant
    assert a == b


def test_changed_title_changes_hash():
    assert content_hash("A", "B", {}) != content_hash("A2", "B", {})


def test_changed_property_changes_hash():
    assert content_hash("A", "B", {"x": 1}) != content_hash("A", "B", {"x": 2})


def test_none_body_is_stable():
    assert content_hash("A", None, {}) == content_hash("A", None, {})
