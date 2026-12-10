"""Unit tests for the S3-B LLM relation namer (no DB, no network).

Mirrors tests/test_embedder_client.py: an injected httpx.MockTransport stands in for
the Anthropic API, so the parsing + fail-open contract is tested without a key.
"""
from types import SimpleNamespace

import httpx

from ocellio.curator.relation_namer import (
    FakeRelationNamer,
    HttpRelationNamer,
    NamingResult,
    make_relation_namer,
)

VOCAB = ["depends_on", "part_of", "implements"]


def _namer(handler):
    return HttpRelationNamer("https://api.anthropic.com/v1/messages", model="m",
                             api_key="k", transport=httpx.MockTransport(handler))


def _tool_use(inp):
    return httpx.Response(200, json={"content": [
        {"type": "text", "text": "ignored"},
        {"type": "tool_use", "name": "name_relation", "input": inp}]})


async def test_parses_named_relation():
    namer = _namer(lambda req: _tool_use({"link": True, "label": "depends_on", "confidence": 0.9}))
    res = await namer.name(src_title="A", dst_title="B", src_kind="task", dst_kind="project",
                           candidate_labels=VOCAB, confidence=0.85)
    assert res == NamingResult(link=True, label="depends_on", llm_confidence=0.9)


async def test_no_link_returns_link_false():
    namer = _namer(lambda req: _tool_use({"link": False}))
    res = await namer.name(src_title="A", dst_title="B", src_kind=None, dst_kind=None,
                           candidate_labels=VOCAB, confidence=0.8)
    assert res is not None and res.link is False and res.label is None


async def test_offcontract_label_coerced_to_mentions():
    namer = _namer(lambda req: _tool_use({"link": True, "label": "frobnicate"}))
    res = await namer.name(src_title="A", dst_title="B", src_kind=None, dst_kind=None,
                           candidate_labels=VOCAB, confidence=0.8)
    assert res.link is True and res.label == "mentions"


async def test_http_error_fails_open_to_none():
    namer = _namer(lambda req: httpx.Response(500, json={"error": "boom"}))
    assert await namer.name(src_title="A", dst_title="B", src_kind=None, dst_kind=None,
                            candidate_labels=VOCAB, confidence=0.8) is None


async def test_malformed_body_fails_open_to_none():
    namer = _namer(lambda req: httpx.Response(200, json={"content": [{"type": "text", "text": "hi"}]}))
    assert await namer.name(src_title="A", dst_title="B", src_kind=None, dst_kind=None,
                            candidate_labels=VOCAB, confidence=0.8) is None


async def test_sends_forced_tool_and_key_header():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        import json
        seen["key"] = req.headers.get("x-api-key")
        seen["payload"] = json.loads(req.content)
        return _tool_use({"link": True, "label": "part_of"})

    namer = _namer(handler)
    await namer.name(src_title="A", dst_title="B", src_kind="x", dst_kind="y",
                     candidate_labels=VOCAB, confidence=0.8)
    assert seen["key"] == "k"
    assert seen["payload"]["tool_choice"] == {"type": "tool", "name": "name_relation"}
    # label enum offered to the model includes the vocab + the 'mentions' fallback
    enum = seen["payload"]["tools"][0]["input_schema"]["properties"]["label"]["enum"]
    assert "depends_on" in enum and "mentions" in enum


# --------------------------------------------------------------------------- #
# factory (opt-in)
# --------------------------------------------------------------------------- #
def _settings(**kw):
    base = dict(llm_relation_naming_enabled=False, llm_api_key="",
                llm_api_url="u", llm_model="m", llm_timeout=8.0)
    base.update(kw)
    return SimpleNamespace(**base)


def test_factory_disabled_by_default():
    assert make_relation_namer(_settings()) is None


def test_factory_none_without_key():
    assert make_relation_namer(_settings(llm_relation_naming_enabled=True)) is None


def test_factory_builds_when_enabled_with_key():
    n = make_relation_namer(_settings(llm_relation_naming_enabled=True, llm_api_key="sk-x"))
    assert isinstance(n, HttpRelationNamer)


async def test_fake_namer_records_calls():
    fake = FakeRelationNamer(NamingResult(link=True, label="implements"))
    res = await fake.name(src_title="A", dst_title="B", src_kind=None, dst_kind=None,
                          candidate_labels=VOCAB, confidence=0.8)
    assert res.label == "implements" and len(fake.calls) == 1
