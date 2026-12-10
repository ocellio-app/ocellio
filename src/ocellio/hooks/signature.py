"""GitHub webhook HMAC verification (X-Hub-Signature-256 over the raw body)."""
from __future__ import annotations

import hashlib
import hmac


def verify_github_signature(secret: str, body: bytes, header: str | None) -> bool:
    """True iff `header` is a valid sha256 HMAC of `body` under `secret`.
    Empty secret or missing/malformed header → False."""
    if not secret or not header or not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)
