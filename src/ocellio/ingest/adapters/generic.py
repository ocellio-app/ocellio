"""Generic ingest adapter: a producer-supplied {kind,title,body,properties,links}
payload into core node fields + edge specs. Structural validation only (kind/title
present, links well-formed); KIND_CONTRACTS enforcement happens in the gate."""
from __future__ import annotations


class GenericParseError(Exception):
    """Raised on a structurally invalid generic ingest body (→ HTTP 422)."""


def parse_generic(body: dict) -> tuple[dict, list[dict]]:
    kind = body.get("kind")
    title = body.get("title")
    context = body.get("context")
    if not isinstance(kind, str) or not kind.strip():
        raise GenericParseError("'kind' is required")
    if not isinstance(title, str) or not title.strip():
        raise GenericParseError("'title' is required")
    if not isinstance(context, str) or not context.strip():
        raise GenericParseError("'context' is required")

    edge_specs: list[dict] = []
    for link in body.get("links") or []:
        if not isinstance(link, dict) or not link.get("to_id") or not link.get("relation"):
            raise GenericParseError("each link needs {to_id, relation}")
        edge_specs.append({"to_id": str(link["to_id"]),
                           "relation": str(link["relation"])})

    node_fields = {
        "title": title,
        "kind": kind,
        "body": body.get("body"),
        "properties": body.get("properties") or {},
        "context": body.get("context"),
    }
    return node_fields, edge_specs
