"""
ocellio.mcp.formatting — preview truncation and node serialisation helpers.

Design rules (locked S2-D contracts §7):
- PREVIEW_LEN defaults to 400 characters; override via OCELLIO_MCP_PREVIEW_LEN.
- truncate_body(body, limit) → str | None:
    Returns None for None/empty body.
    Returns body unchanged if len(body) <= limit.
    Returns body[:limit] otherwise.
- node_to_preview(row) → dict: node dict with body replaced by body_preview.
- node_to_full(row) → dict: node dict with full body (get_entity only).
- ISO8601 serialisation: datetime objects are rendered via isoformat(); UUIDs
  are cast to str so downstream JSON serialisation never fails.
- props_to_obj(val): node and edge properties leave the MCP layer as decoded
  JSON objects, never as the jsonb text asyncpg returns (F042).
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any
from uuid import UUID

# Default preview length — configurable via env var.
PREVIEW_LEN: int = int(os.environ.get("OCELLIO_MCP_PREVIEW_LEN", "400"))


def truncate_body(body: str | None, limit: int = PREVIEW_LEN) -> str | None:
    """
    Truncate *body* to *limit* characters.

    Returns None for None or empty string.
    Returns body unchanged if it is shorter than or equal to *limit*.
    Returns body[:limit] otherwise.
    """
    if not body:
        return None
    if len(body) <= limit:
        return body
    return body[:limit]


def props_to_obj(val: dict[str, Any] | str | None) -> Any:
    """
    Decode a jsonb ``properties`` value for an MCP response (F042).

    asyncpg returns jsonb as its JSON text because the pool registers no
    codec; agents must still receive a JSON object, not a JSON string they
    have to parse before they can merge and send it back to update_entity.

    - str  → json.loads(val). No fallback: jsonb text is always valid JSON,
      so a parse error is a real defect and fails loudly.
    - None → {} (absent properties read as an empty object). This covers a
      missing value and a stored jsonb 'null' alike: the columns are only
      NOT NULL, without a jsonb_typeof CHECK, so legacy rows can hold JSON
      null, and it means "no properties" just as SQL NULL would.
    - dict → returned as-is (already decoded upstream).

    Any other stored non-object (legacy jsonb array, string, number) is
    returned decoded but otherwise unchanged — the response shows what is
    stored, it does not invent an object that would hide it.

    Why here and not with ``set_type_codec('jsonb', ...)`` in db/pool.py:
    the jsonb write sites (18 when F042 was fixed — core, ops/rebuild,
    curator, auth, web/shares, integrations) send ``json.dumps(x)`` into
    ``$n::jsonb``. A codec would encode that text a second time, storing a
    jsonb *string* instead of an object — ``jsonb_typeof`` turns 'string',
    ``->>`` yields NULL, and ``payload || $n::jsonb`` (curator/apply.py)
    builds an array. Decoding at the response boundary leaves every write
    path untouched; tests/mcp/test_properties_object.py guards that.
    """
    decoded = json.loads(val) if isinstance(val, str) else val
    return {} if decoded is None else decoded


def _coerce(val: Any) -> Any:
    """Convert non-JSON-serialisable types to plain Python types."""
    if isinstance(val, UUID):
        return str(val)
    if isinstance(val, datetime):
        return val.isoformat()
    return val


def _coerce_row(row: dict) -> dict:
    """Apply _coerce to all values in a row dict."""
    return {k: _coerce(v) for k, v in row.items()}


def pick_properties(props: Any, keys: list[str] | None) -> Any:
    """FR-2 (task 06b088ca, owner 2026-11-28): field selection for previews.
    None = all properties; a list keeps only those keys ([] = none). A
    project can carry ~50 properties, which drowned a session start."""
    if keys is None or not isinstance(props, dict):
        return props
    wanted = set(keys)
    return {k: v for k, v in props.items() if k in wanted}


def node_to_preview(row: dict, limit: int | None = None,
                    property_keys: list[str] | None = None) -> dict:
    """
    Convert a node DB row to a preview-truncated dict for list/search results.

    Fields included:
        id, kind, title, body_preview (truncated), body_length,
        body_truncated, properties, context, status, version, updated_at

    ``body`` is replaced by ``body_preview`` (truncated to *limit*, default
    PREVIEW_LEN; 0 → None, metadata only). body_length/body_truncated let
    callers judge what they are missing (wave 1 #2/#3).
    """
    coerced = _coerce_row(row)
    effective = PREVIEW_LEN if limit is None else limit
    body = row.get("body") or ""
    return {
        "id": coerced.get("id"),
        "kind": coerced.get("kind"),
        "title": coerced.get("title"),
        "body_preview": None if effective == 0 else truncate_body(row.get("body"), effective),
        "body_length": len(body),
        "body_truncated": len(body) > effective,
        "properties": pick_properties(props_to_obj(coerced.get("properties")),
                                      property_keys),
        "context": coerced.get("context"),
        "status": coerced.get("status"),
        "version": coerced.get("version"),
        "updated_at": coerced.get("updated_at"),
    }


def node_to_full(row: dict) -> dict:
    """
    Convert a node DB row to a full dict (no body truncation).

    Used only by get_entity — the only tool that returns the untruncated body.
    Includes all fields: id, kind, title, body, properties, context, status,
    version, confidence, created_at, created_by, updated_at, updated_by.
    """
    coerced = _coerce_row(row)
    return {
        "id": coerced.get("id"),
        "kind": coerced.get("kind"),
        "title": coerced.get("title"),
        "body": coerced.get("body"),
        "properties": props_to_obj(coerced.get("properties")),
        "context": coerced.get("context"),
        "status": coerced.get("status"),
        "version": coerced.get("version"),
        "confidence": coerced.get("confidence"),
        "created_at": coerced.get("created_at"),
        "created_by": coerced.get("created_by"),
        "updated_at": coerced.get("updated_at"),
        "updated_by": coerced.get("updated_by"),
    }


def node_to_write_result(row: dict) -> dict:
    """
    Convert a node DB row to a write-result dict (save_entity / update_entity).

    Returns the full node (budget already spent on the write). Includes
    id, kind, title, body, properties, context, status, version,
    created_at, updated_at.
    """
    coerced = _coerce_row(row)
    return {
        "id": coerced.get("id"),
        "kind": coerced.get("kind"),
        "title": coerced.get("title"),
        "body": coerced.get("body"),
        "properties": props_to_obj(coerced.get("properties")),
        "context": coerced.get("context"),
        "status": coerced.get("status"),
        "version": coerced.get("version"),
        "created_at": coerced.get("created_at"),
        "updated_at": coerced.get("updated_at"),
    }


def edge_to_dict(row: dict) -> dict:
    """Convert an edge DB row to a plain dict suitable for JSON serialisation."""
    coerced = _coerce_row(row)
    return {
        "id": coerced.get("id"),
        "src_id": coerced.get("src_id"),
        "dst_id": coerced.get("dst_id"),
        "label": coerced.get("label"),
        "properties": props_to_obj(coerced.get("properties")),
        "context": coerced.get("context"),
        "version": coerced.get("version"),
        "valid_from": coerced.get("valid_from"),
        "valid_to": coerced.get("valid_to"),
    }
