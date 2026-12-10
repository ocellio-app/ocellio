"""Shared MCP call helpers for the scope test modules.

Each call is one real JSON-RPC round trip (fresh app + lifespan, real bearer
auth), built on the harness in test_write_tools.py. That file is already over
700 lines, so the wrappers live here once instead of being copied into every
module that needs them.
"""
from __future__ import annotations

from typing import Any

import httpx
from asyncpg import Pool
from httpx import ASGITransport

from test_write_tools import (
    _extract_tool_payload,
    _make_mcp_app,
    _mcp_call,
    run_lifespan,
)


async def call_tool(pool: Pool, token: str, tool: str,
                    args: dict[str, Any]) -> dict[str, Any]:
    """Call *tool* with *token* and return its JSON payload — the result or
    the error envelope, whichever the tool produced."""
    app = _make_mcp_app(pool)
    async with run_lifespan(app):
        async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                     base_url="http://testserver") as client:
            payload = _extract_tool_payload(await _mcp_call(client, token, tool, args))
    assert payload is not None
    return payload


async def call_ok(pool: Pool, token: str, tool: str,
                  args: dict[str, Any]) -> dict[str, Any]:
    """call_tool for a call that must succeed (setup steps)."""
    payload = await call_tool(pool, token, tool, args)
    assert "error" not in payload, f"{tool} failed: {payload}"
    return payload
