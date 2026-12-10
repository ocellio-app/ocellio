import json
import urllib.parse
import pytest
from ocellio.hooks.router import _parse_github_payload


def test_parse_raw_json():
    body = json.dumps({"ref": "refs/heads/main"}).encode()
    assert _parse_github_payload(body, "application/json")["ref"] == "refs/heads/main"


def test_parse_form_urlencoded():
    inner = json.dumps({"ref": "refs/heads/main", "commits": []})
    body = ("payload=" + urllib.parse.quote(inner)).encode()
    out = _parse_github_payload(body, "application/x-www-form-urlencoded")
    assert out["ref"] == "refs/heads/main"


def test_parse_form_with_charset_suffix():
    inner = json.dumps({"ref": "x"})
    body = ("payload=" + urllib.parse.quote(inner)).encode()
    out = _parse_github_payload(body, "application/x-www-form-urlencoded; charset=utf-8")
    assert out["ref"] == "x"


def test_parse_form_missing_payload_raises():
    with pytest.raises(ValueError):
        _parse_github_payload(b"nope=1", "application/x-www-form-urlencoded")


def test_parse_bad_json_raises():
    with pytest.raises(ValueError):
        _parse_github_payload(b"{not json", "application/json")
