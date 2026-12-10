"""
ocellio.auth.tokens — token generation, hashing, and timing-safe verification.

Design constraints (locked auth contracts):
- Personal tokens use prefix 'pt_' followed by 32 base62 chars (total 35 chars).
- Base62 body uses rejection sampling on CSPRNG bytes to eliminate modulo bias.
  Only bytes in [0, BASE62_REJECT_THRESHOLD) are accepted; threshold = 4 × 62 = 248
  so accepted range divides exactly by 62.
- Only SHA-256 hex digests are stored; plaintexts are never persisted.
- All comparisons are timing-safe via hmac.compare_digest.
"""

import hashlib
import hmac
import secrets

BASE62 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"

# 4 × 62 = 248.  Bytes [0, 248) divide evenly into 62 slots (4 per slot).
# Bytes [248, 256) would bias slots 0-7 by one extra hit each — rejected.
BASE62_REJECT_THRESHOLD = 248  # 4 × 62


def _base62_body(length: int) -> str:
    """
    Return `length` uniformly distributed base62 characters.

    Uses rejection sampling: draw CSPRNG bytes, discard any >= 248, map
    accepted bytes to alphabet via byte % 62.  Over-requests a small buffer
    each iteration to reduce the expected number of rounds to ~1.
    """
    chars: list[str] = []
    while len(chars) < length:
        needed = length - len(chars)
        # Request a buffer slightly larger than needed to reduce iterations.
        # On average ~3.1% of bytes are rejected (8/256), so +max(4, n//8) is plenty.
        buf = secrets.token_bytes(needed + max(4, needed // 8))
        for byte in buf:
            if byte >= BASE62_REJECT_THRESHOLD:
                continue
            chars.append(BASE62[byte % 62])
            if len(chars) == length:
                break
    return "".join(chars)


def generate_personal_token() -> str:
    """
    Generate a personal token: 'pt_' + 32 uniformly random base62 chars.

    Returns the plaintext token (35 chars total).  Only the hash should be
    stored; the plaintext must be shown to the user exactly once and discarded.
    """
    return f"pt_{_base62_body(32)}"


def generate_oauth_access_token() -> str:
    """
    Generate an OAuth access token: 'ot_' + 32 uniformly random base62 chars.

    Returns the plaintext token (35 chars total).  Only the SHA-256 hash is
    stored in oauth_access_tokens.token_hash; the plaintext is returned once
    to the client and never persisted.
    """
    return f"ot_{_base62_body(32)}"


def generate_oauth_refresh_token() -> str:
    """
    Generate an OAuth refresh token: 'or_' + 32 uniformly random base62 chars.

    Returns the plaintext token (35 chars total).  Only the SHA-256 hash is
    stored in oauth_refresh_tokens.token_hash.  Refresh tokens are rotated on
    every use (old token revoked, new token issued atomically).
    """
    return f"or_{_base62_body(32)}"


def generate_webhook_token() -> str:
    """Generate a generic-webhook token: 'whk_' + 32 uniformly random base62 chars.

    Returned plaintext is shown to the admin exactly once; only its sha256 hash
    is stored (webhook_sources.secret_hash)."""
    return f"whk_{_base62_body(32)}"


def hash_token(token: str) -> str:
    """
    Return the SHA-256 hex digest of `token`.

    This is the value stored in the database.  The original plaintext is
    never stored.
    """
    return hashlib.sha256(token.encode()).hexdigest()


def verify_token(token: str, stored_hash: str) -> bool:
    """
    Timing-safe check that `hash_token(token) == stored_hash`.

    Uses hmac.compare_digest on the hex strings to prevent timing side-channel
    attacks that could leak information about the stored hash.
    """
    computed = hash_token(token)
    return hmac.compare_digest(computed, stored_hash)
