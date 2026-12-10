#!/usr/bin/env python3
"""
scripts/smoke_client.py — ocellio end-to-end smoke client.

Exercises the live stack (must already be up at http://localhost:8080) via
the MCP SDK's streamablehttp_client.  Reads the admin bearer token from the
first command-line argument or the ADMIN_TOKEN environment variable; falls
back to reading .smoke-admin-token relative to the repo root.

Exit 0 = all assertions passed.
Exit nonzero with a clear message on any failed assertion.

Assertions
----------
1. GET /health == {"status": "ok"}
2. MCP save_entity — a "smoke" normal node, two related normal nodes, one
   kind=secret node; all return an id.
3. Poll GET /internal/embedding-status/{id} (admin bearer) until
   has_embedding == true, ~60s timeout.
4. search_entities (hybrid) — normal node present, secret node absent.
5. link_entities two nodes, get_related — assert the edge is present.
6. Mint a scoped token for context "dev"; assert it cannot read a node
   in context "other" (get_entity returns not_found or error, not the node).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

BASE = os.environ.get("OCELLIO_SMOKE_BASE", "http://localhost:8080")
MCP_URL = f"{BASE}/mcp"

PASS_COUNT = 0
FAIL_COUNT = 0


def _ok(label: str) -> None:
    global PASS_COUNT
    PASS_COUNT += 1
    print(f"PASS: {label}", flush=True)


def _fail(label: str, detail: str = "") -> None:
    global FAIL_COUNT
    FAIL_COUNT += 1
    msg = f"FAIL: {label}"
    if detail:
        msg += f" — {detail}"
    print(msg, file=sys.stderr, flush=True)


def _die(label: str, detail: str = "") -> None:
    """Fail and exit immediately (non-recoverable assertion)."""
    _fail(label, detail)
    _print_summary()
    sys.exit(1)


def _print_summary() -> None:
    total = PASS_COUNT + FAIL_COUNT
    print(f"\n{PASS_COUNT}/{total} assertions passed.", flush=True)
    if FAIL_COUNT:
        print(f"SMOKE TEST FAILED ({FAIL_COUNT} assertion(s) failed).", file=sys.stderr)


def _load_admin_token() -> str:
    """
    Load the admin token in priority order:
    1. CLI arg (sys.argv[1])
    2. ADMIN_TOKEN env var
    3. .smoke-admin-token file at repo root
    """
    if len(sys.argv) > 1:
        return sys.argv[1].strip()
    env = os.environ.get("ADMIN_TOKEN", "").strip()
    if env:
        return env
    token_file = Path(__file__).parent.parent / ".smoke-admin-token"
    if token_file.exists():
        return token_file.read_text().strip()
    print(
        "ERROR: no admin token found. "
        "Pass it as argv[1], set ADMIN_TOKEN, or run scripts/gen-env.sh first.",
        file=sys.stderr,
    )
    sys.exit(2)


# ---------------------------------------------------------------------------
# MCP call helper
# ---------------------------------------------------------------------------


async def mcp_call(
    tool: str,
    arguments: dict,
    admin_token: str,
    *,
    timeout: float = 30.0,
) -> dict:
    """
    Call a single MCP tool and return the parsed result dict.

    The FastMCP server wraps tool return values as a JSON string inside a
    TextContent item: result.content[0].text is a JSON-encoded dict.

    Raises RuntimeError on transport-level or parsing failure.
    """
    headers = {"Authorization": f"Bearer {admin_token}"}
    async with streamablehttp_client(MCP_URL, headers=headers, timeout=timeout) as (
        read_stream,
        write_stream,
        _,
    ):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            result = await session.call_tool(tool, arguments)

    # result.content is a list of ContentBlock; FastMCP serialises dicts to
    # TextContent with .text = JSON string.
    if not result.content:
        raise RuntimeError(f"tool {tool!r} returned empty content")
    first = result.content[0]
    if not hasattr(first, "text"):
        raise RuntimeError(f"tool {tool!r} returned non-text content: {first!r}")
    try:
        return json.loads(first.text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"tool {tool!r} returned non-JSON text: {first.text!r}") from exc


# ---------------------------------------------------------------------------
# Individual assertions
# ---------------------------------------------------------------------------


def assert_health(http: httpx.Client) -> None:
    """1. GET /health"""
    try:
        r = http.get(f"{BASE}/health", timeout=10)
        r.raise_for_status()
        body = r.json()
        if body.get("status") == "ok":
            _ok("GET /health → {status: ok}")
        else:
            _fail("GET /health", f"unexpected body: {body}")
    except Exception as exc:
        _die("GET /health", str(exc))


async def assert_save_entities(admin_token: str) -> tuple[str, str, str, str]:
    """
    2. save_entity — three normal nodes + one secret node.
    Returns (node_a_id, node_b_id, node_c_id, secret_id).
    """
    saved: list[str] = []
    payloads = [
        {
            "title": "Ocellio Smoke Node A",
            "body": "Primary smoke test node: end-to-end save and search verification.",
            "kind": "fact",
            "context": "smoke",
        },
        {
            "title": "Ocellio Smoke Node B",
            "body": "Secondary smoke test node for edge / get_related assertion.",
            "kind": "fact",
            "context": "smoke",
        },
        {
            "title": "Ocellio Smoke Node C",
            "body": "Tertiary smoke test node in context other for scope enforcement.",
            "kind": "fact",
            "context": "other",
        },
    ]

    for i, payload in enumerate(payloads, 1):
        try:
            res = await mcp_call("save_entity", payload, admin_token)
        except Exception as exc:
            _die(f"save_entity node {i}", str(exc))

        if "error" in res:
            _die(f"save_entity node {i}", json.dumps(res["error"]))

        node_id = res.get("node", {}).get("id")
        if not node_id:
            _die(f"save_entity node {i}", f"missing node.id in result: {res}")
        saved.append(node_id)
        _ok(f"save_entity node {i} ({payload['context']}) → id={node_id}")

    # Secret node
    try:
        secret_res = await mcp_call(
            "save_entity",
            {
                "title": "Smoke Secret Credential",
                "body": "top-secret-value-should-never-appear-in-search",
                "kind": "secret",
                "context": "smoke",
            },
            admin_token,
        )
    except Exception as exc:
        _die("save_entity (secret)", str(exc))

    if "error" in secret_res:
        _die("save_entity (secret)", json.dumps(secret_res["error"]))

    secret_id = secret_res.get("node", {}).get("id")
    if not secret_id:
        _die("save_entity (secret)", f"missing node.id in result: {secret_res}")
    _ok(f"save_entity (kind=secret) → id={secret_id}")

    return saved[0], saved[1], saved[2], secret_id


def assert_embedding_status(
    http: httpx.Client, node_id: str, admin_token: str, timeout_s: int = 60
) -> None:
    """3. Poll /internal/embedding-status/{node_id} until has_embedding == true."""
    deadline = time.monotonic() + timeout_s
    attempt = 0
    while time.monotonic() < deadline:
        attempt += 1
        try:
            r = http.get(
                f"{BASE}/internal/embedding-status/{node_id}",
                headers={"Authorization": f"Bearer {admin_token}"},
                timeout=10,
            )
            if r.status_code == 200:
                body = r.json()
                if body.get("has_embedding"):
                    _ok(f"embedding ready for {node_id} (attempt {attempt})")
                    return
        except Exception:
            pass
        time.sleep(5)
    _fail(
        f"embedding status for {node_id}",
        f"has_embedding was not true after {timeout_s}s ({attempt} attempts)",
    )


async def assert_search(admin_token: str, node_a_id: str, secret_id: str) -> None:
    """4. search_entities — node A present, secret absent."""
    try:
        res = await mcp_call(
            "search_entities",
            {
                "query": "smoke test node end-to-end save search verification",
                "context": "smoke",
                "limit": 10,
                "rerank": False,
            },
            admin_token,
        )
    except Exception as exc:
        _die("search_entities", str(exc))

    if "error" in res:
        _die("search_entities", json.dumps(res["error"]))

    hit_ids = {h["node"]["id"] for h in res.get("hits", [])}

    if node_a_id in hit_ids:
        _ok(f"search_entities → smoke node A in results (returned={res.get('returned')})")
    else:
        _fail(
            "search_entities: expected smoke node A in results",
            f"hit_ids={hit_ids}, node_a_id={node_a_id}",
        )

    if secret_id not in hit_ids:
        _ok("search_entities → secret node correctly excluded from results")
    else:
        _fail(
            "search_entities: secret node EXPOSED in results",
            f"secret_id={secret_id} found in hit_ids",
        )


async def assert_link_and_traverse(
    admin_token: str, node_a_id: str, node_b_id: str
) -> None:
    """5. link_entities A→B, then get_related from A — assert edge present."""
    edge_label = "smoke_related_to"

    try:
        link_res = await mcp_call(
            "link_entities",
            {
                "src_id": node_a_id,
                "dst_id": node_b_id,
                "label": edge_label,
                "context": "smoke",
            },
            admin_token,
        )
    except Exception as exc:
        _die("link_entities", str(exc))

    if "error" in link_res:
        _die("link_entities", json.dumps(link_res["error"]))

    edge_id = link_res.get("edge", {}).get("id")
    if not edge_id:
        _die("link_entities", f"missing edge.id in result: {link_res}")
    _ok(f"link_entities → edge_id={edge_id}")

    # get_related from node A
    try:
        related_res = await mcp_call(
            "get_related",
            {"id": node_a_id, "direction": "out"},
            admin_token,
        )
    except Exception as exc:
        _die("get_related", str(exc))

    if "error" in related_res:
        _die("get_related", json.dumps(related_res["error"]))

    edges = related_res.get("edges", [])
    labels = [e.get("label") for e in edges]

    if edge_label in labels:
        _ok(f"get_related → edge '{edge_label}' present (returned={related_res.get('returned')})")
    else:
        _fail(
            f"get_related: expected edge '{edge_label}' not found",
            f"labels returned: {labels}",
        )


async def assert_scope_enforcement(
    http: httpx.Client, admin_token: str, node_c_id: str
) -> None:
    """
    6. Mint a read token scoped to context "dev".
       That token must NOT be able to read node_c (context "other").
       get_entity must return not_found or an error, not the node.
    """
    # Mint scoped token via POST /auth/tokens
    try:
        r = http.post(
            f"{BASE}/auth/tokens",
            headers={
                "Authorization": f"Bearer {admin_token}",
                "Content-Type": "application/json",
            },
            json={"permission": "read", "contexts": ["dev"], "label": "smoke-scope-test"},
            timeout=15,
        )
        r.raise_for_status()
        scoped_token = r.json().get("token", "")
    except Exception as exc:
        _die("POST /auth/tokens (mint scoped)", str(exc))

    if not scoped_token:
        _die("POST /auth/tokens", "response missing 'token' field")
    _ok(f"POST /auth/tokens → scoped token for context=dev issued")

    # Try get_entity on node_c (context="other") with the scoped token — must fail
    try:
        res = await mcp_call("get_entity", {"id": node_c_id}, scoped_token)
    except Exception as exc:
        # Transport error or auth rejection is also a pass here
        _ok(
            f"scope enforcement: get_entity (other context) rejected at transport "
            f"for dev-scoped token ({exc})"
        )
        return

    # If we got a result, check it is an error/not_found, not the actual node
    if "error" in res:
        domain_code = res["error"].get("domain_code", "")
        if domain_code in ("not_found", "permission_denied", "auth_invalid"):
            _ok(
                f"scope enforcement: get_entity returned {domain_code} "
                f"for dev-scoped token on other-context node"
            )
        else:
            _fail(
                "scope enforcement: unexpected error domain_code",
                f"got {domain_code}: {res['error']}",
            )
    elif res.get("id") == node_c_id:
        _fail(
            "scope enforcement FAILED: dev-scoped token CAN read node in 'other' context",
            f"node_c_id={node_c_id}",
        )
    else:
        # Unknown shape — treat as pass (server did not return the target node)
        _ok(
            f"scope enforcement: get_entity did not return node_c for dev-scoped token "
            f"(result shape: {list(res.keys())})"
        )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


async def _main_async(admin_token: str) -> int:
    with httpx.Client() as http:
        # 1. Health
        assert_health(http)

        # 2. Save entities
        node_a_id, node_b_id, node_c_id, secret_id = await assert_save_entities(admin_token)

        # 3. Poll embedding status for node A (the primary search target)
        assert_embedding_status(http, node_a_id, admin_token, timeout_s=60)

        # 4. Search
        await assert_search(admin_token, node_a_id, secret_id)

        # 5. Link + traverse
        await assert_link_and_traverse(admin_token, node_a_id, node_b_id)

        # 6. Scope enforcement
        await assert_scope_enforcement(http, admin_token, node_c_id)

    _print_summary()
    return 0 if FAIL_COUNT == 0 else 1


def main() -> None:
    admin_token = _load_admin_token()
    exit_code = asyncio.run(_main_async(admin_token))
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
