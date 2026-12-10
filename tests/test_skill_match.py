from ocellio.mcp.skill_match import (
    compare_skill_versions,
    match_skill,
    parse_skill_version,
    suggest_candidates,
)


def _s(name, triggers=None, version="v1.0.0"):
    return {"id": name, "title": name,
            "properties": {"name": name, "trigger_phrases": triggers or [], "version": version}}


def test_parse_version():
    assert parse_skill_version("v1.2.0") == (1, 2, 0)
    assert parse_skill_version("v1") == (1, 0, 0)
    assert parse_skill_version("2.3") == (2, 3, 0)
    assert parse_skill_version("") is None
    assert parse_skill_version("v1.2.3.4") is None
    assert parse_skill_version("vx") is None


def test_compare_versions():
    assert compare_skill_versions("v1.2.0", "v1.1.0") > 0
    assert compare_skill_versions("v1.0.0", "v2.0.0") < 0
    assert compare_skill_versions("v1.0.0", "v1.0.0") == 0
    assert compare_skill_versions(None, "v1") < 0   # unparseable sorts below
    assert compare_skill_versions("v1", None) > 0


def test_match_exact_name():
    m = match_skill("5-whys", [_s("5-whys", ["5 Whys"]), _s("stride", ["STRIDE"])])
    assert m["kind"] == "match" and m["tier"] == "name"
    assert m["node"]["properties"]["name"] == "5-whys"


def test_match_trigger_case_insensitive():
    m = match_skill("root cause", [_s("5-whys", ["5 Whys", "Root Cause"])])
    assert m["kind"] == "match" and m["tier"] == "trigger"


def test_name_beats_trigger():
    # "stride" is the name of one and (hypothetically) a trigger of another → name wins.
    skills = [_s("other", ["stride"]), _s("stride", ["STRIDE"])]
    m = match_skill("stride", skills)
    assert m["tier"] == "name" and m["node"]["properties"]["name"] == "stride"


def test_match_picks_highest_version():
    m = match_skill("x", [_s("x", version="v1.0.0"), _s("x", version="v2.1.0")])
    assert m["node"]["properties"]["version"] == "v2.1.0"


def test_no_match_returns_candidates():
    m = match_skill("mortem", [_s("pre-mortem"), _s("post-mortem")])
    assert m["kind"] == "not_found"
    assert set(m["candidates"]) <= {"pre-mortem", "post-mortem"}


def test_suggest_candidates_scoring():
    cands = suggest_candidates("pre", [_s("pre-mortem"), _s("post-mortem"), _s("stride")])
    assert cands[0] == "pre-mortem"  # prefix match ranks first
