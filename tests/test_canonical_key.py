import pytest
from ocellio.canon.canonical_key import canonical_key


@pytest.mark.parametrize("surface,expected", [
    ("ACME-Labs", "acmelabs"),
    ("acme labs", "acmelabs"),
    ("acmelabs", "acmelabs"),
    ("ACME_Labs", "acmelabs"),
    ("Privät!", "privat"),
    ("Größe", "grosse"),
    ("  Hello World  ", "helloworld"),
])
def test_canonical_key(surface, expected):
    assert canonical_key(surface) == expected


def test_distinct_short_forms_keep_distinct_keys():
    assert canonical_key("acme") != canonical_key("acme-labs")


# prod-audit B1: non-Latin surfaces must NOT all collapse to the same empty key
# (which silently merged unrelated contexts/labels and enabled a scope bypass).


def test_ascii_behaviour_unchanged():
    # The fix must not change any ASCII result.
    assert canonical_key("ACME Labs") == canonical_key("acme-labs") == "acmelabs"
    assert canonical_key("Größe") == "grosse"
    assert canonical_key("C") == "c"


def test_non_ascii_scripts_are_not_collapsed():
    for surface in ("研究", "中国", "Россия"):
        assert canonical_key(surface) != ""
    # distinct non-Latin surfaces keep distinct keys
    assert canonical_key("研究") != canonical_key("中国")
    assert canonical_key("Россия") != canonical_key("中国")
    # deterministic
    assert canonical_key("研究") == canonical_key("研究")


def test_symbol_only_surfaces_get_distinct_stable_keys():
    lock, key = canonical_key("🔒"), canonical_key("🔑")
    assert lock and key and lock != key            # non-empty, not collapsed
    assert canonical_key("🔒") == lock             # stable / deterministic
    assert canonical_key("!!!") != canonical_key("???")


def test_secret_kind_detection_unaffected():
    # is_secret_kind rides on canonical_key; 'secret' and its folds still map.
    assert canonical_key("secret") == "secret"
    assert canonical_key("Se-Cret") == "secret"
    assert canonical_key("🔒") != "secret"
