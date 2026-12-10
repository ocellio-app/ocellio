"""Output-format negotiation for the public ``/share/<token>`` route.

Ported 1:1 from plexus v1 (``src/ui/pages/shared_entity_formats.ts``), rebranded.
The share link renders an entity in one of three formats, chosen via query params:

    (default)                   -> HTML  (human in a browser)
    ?raw    or ?format=md       -> MD    (LLM / terminal via `glow`)
    ?raw=json or ?format=json   -> JSON  (CLI / `jq` / pipes)

``?raw`` wins over ``?format`` (the more explicit machine signal). Unknown values
fall back to HTML so a typo never produces a broken 406. The HTML path keeps its
own renderer (shared_entity.html); this module only does the two non-HTML
serialisers plus the negotiation helper.
"""
from __future__ import annotations

import json
from typing import Any

CONTENT_TYPES = {
    "html": "text/html; charset=utf-8",
    "md": "text/markdown; charset=utf-8",
    "json": "application/json; charset=utf-8",
}


def parse_share_format(params: Any) -> str:
    """Decide which format to render from a query mapping (Starlette QueryParams
    or any object with ``.get``). ``?raw`` (bare) counts as markdown."""
    raw = params.get("raw")
    if raw is not None:
        r = raw.lower()
        if raw == "" or r == "md":
            return "md"
        if r == "json":
            return "json"
        if r == "html":
            return "html"
        return "html"  # unknown raw value -> html (safer than 406)
    fmt = params.get("format")
    if fmt is not None:
        f = fmt.lower()
        if f in ("md", "markdown"):
            return "md"
        if f == "json":
            return "json"
        if f == "html":
            return "html"
        return "html"
    return "html"


def _attributes(node: dict) -> dict:
    """Normalise the jsonb ``properties`` column (asyncpg may hand back a str)."""
    props = node.get("properties")
    if isinstance(props, dict):
        return props
    if isinstance(props, str) and props.strip():
        try:
            val = json.loads(props)
            return val if isinstance(val, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _iso(value: Any) -> Any:
    return value.isoformat() if hasattr(value, "isoformat") else value


def render_shared_entity_markdown(node: dict) -> str:
    """Plain markdown for LLM/terminal consumption (``curl … | glow``). Shape
    matches v1: title, body (verbatim), metadata block, attributes fence, footer."""
    parts: list[str] = [f"# {node['title']}", ""]
    body = node.get("body") or ""
    if body.strip():
        parts.append(body)
        parts.append("")
    parts += ["---", "",
              f"**kind:** {node['kind']}  ",
              f"**context:** {node['context']}  ",
              f"**status:** {node['status']}", ""]
    attrs = _attributes(node)
    if attrs:
        parts += ["```json", json.dumps(attrs, indent=2, ensure_ascii=False), "```", ""]
    parts += ["---", "",
              "*Shared via ocellio — read-only snapshot, one-time link.*", ""]
    return "\n".join(parts)


def render_shared_entity_json(node: dict) -> str:
    """Pretty (2-space) JSON for pipe-friendly CLI consumption (``curl … | jq``).
    PUBLIC endpoint: dashboard-internal attribution (created_by/updated_by) is
    intentionally omitted — the anonymous recipient just wants the content."""
    payload = {
        "id": str(node["id"]),
        "kind": node["kind"],
        "title": node["title"],
        "body": node["body"],
        "attributes": _attributes(node),
        "context": node["context"],
        "status": node["status"],
        "version": node["version"],
        "created_at": _iso(node["created_at"]),
        "updated_at": _iso(node["updated_at"]),
    }
    return json.dumps(payload, indent=2, ensure_ascii=False)
