"""MCP handshake instructions and kind descriptions (agent review 2026-11-28,
owner decision "+ok" on option A).

A new client learns the entry point and the writing rules from the initialize
handshake, and list_kinds tells it what each kind is for and which contract
the write gate checks.
"""
from __future__ import annotations

import re

import httpx
import pytest
from httpx import ASGITransport

from _az_helpers import bot_and_admin
from _mcp_helpers import call_ok
from test_write_tools import _JSONRPC_HEADERS, _make_mcp_app, _parse_response, run_lifespan

from ocellio.canon.kind_guide import KIND_DESCRIPTIONS, kind_contract, kind_description
from ocellio.embed.client import StubEmbedder
from ocellio.ingest.contracts import KIND_CONTRACTS
from ocellio.mcp.instructions import INSTRUCTIONS
from ocellio.mcp.server import create_mcp_server


@pytest.mark.asyncio
async def test_initialize_sends_the_instructions(pool):
    app = _make_mcp_app(pool)
    async with run_lifespan(app):
        async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                     base_url="http://testserver") as client:
            resp = await client.post("/", headers=dict(_JSONRPC_HEADERS), json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                           "clientInfo": {"name": "test", "version": "0.0.1"}}})
    result = _parse_response(resp)["result"]
    assert result["instructions"] == INSTRUCTIONS


@pytest.mark.asyncio
async def test_every_tool_the_instructions_name_exists(pool):
    server = create_mcp_server(pool, StubEmbedder())
    tools = {t.name for t in await server.list_tools()}
    named = set(re.findall(r"\b([a-z]+(?:_[a-z]+)+)\b", INSTRUCTIONS))
    # snake_case words that are property names, kinds or relations, not tools
    not_tools = {"session_type", "document_type", "property_keys", "expected_version",
                 "properties_patch", "part_of", "depends_on", "derived_from",
                 "triggered_by", "relates_to"}
    missing = named - not_tools - tools
    assert missing == set(), f"instructions name unknown tools: {missing}"
    assert {"context_load", "load_skill", "save_entity", "update_entity"} <= named


def test_instructions_stay_short():
    assert len(INSTRUCTIONS.splitlines()) <= 50
    assert len(INSTRUCTIONS) <= 3200


def test_contract_mirrors_the_write_gate():
    for name, c in KIND_CONTRACTS.items():
        out = kind_contract(name)
        assert out["required_props"] == list(c.required_props)
        assert out["required_edges"] == list(c.required_edge_relations)
        assert set(out["enum_props"]) == set(c.enum_props)
    assert kind_contract("concept") is None


def test_a_stored_description_wins():
    assert kind_description("task", "Our own words") == "Our own words"
    assert kind_description("task", None) == KIND_DESCRIPTIONS["task"]
    assert kind_description("brand_new_kind", None) is None


@pytest.mark.asyncio
async def test_list_kinds_carries_description_and_contract(pool):
    _, _, _, admin = await bot_and_admin(pool)
    await call_ok(pool, admin, "save_entity",
                  {"title": "A task", "context": "dev", "kind": "task",
                   "properties": {"status": "open"}})
    await call_ok(pool, admin, "save_entity",
                  {"title": "An idea", "context": "dev", "kind": "concept"})
    out = await call_ok(pool, admin, "list_kinds", {"context": "dev"})
    kinds = {k["name"]: k for k in out["kinds"]}
    assert kinds["task"]["description"] == KIND_DESCRIPTIONS["task"]
    assert "in_progress" in kinds["task"]["contract"]["enum_props"]["status"]
    assert kinds["concept"]["description"] == KIND_DESCRIPTIONS["concept"]
    assert "contract" not in kinds["concept"]
