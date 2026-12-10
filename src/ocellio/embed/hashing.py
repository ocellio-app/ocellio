import hashlib
import json
from typing import Any


def content_hash(title: str, body: str | None,
                 properties: dict[str, Any]) -> str:
    """Stable sha256 over the embeddable content. Key-order independent for
    properties so semantically identical nodes share a hash."""
    payload = json.dumps(
        {"title": title, "body": body, "properties": properties},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
