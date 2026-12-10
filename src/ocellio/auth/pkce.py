"""
ocellio.auth.pkce — PKCE S256 verification helper.

Locked contracts (RFC 7636 + ocellio auth design):
- S256 ONLY.  'plain' method and any other value are rejected.
- code_verifier MUST be 43-128 characters of unreserved ASCII
  ([A-Za-z0-9\\-._~]) per RFC 7636 §4.1.
- Verification is timing-safe: the comparison is done with
  hmac.compare_digest to prevent oracle attacks.

Usage::

    from ocellio.auth.pkce import verify_pkce

    # raises ValueError on any failure:
    verify_pkce(code_verifier, code_challenge, code_challenge_method)
"""

import base64
import hashlib
import hmac
import re

# RFC 7636 §4.1: unreserved characters only.
# ABNF: code-verifier = 43*128unreserved
# unreserved = ALPHA / DIGIT / "-" / "." / "_" / "~"
_VERIFIER_RE = re.compile(r"^[A-Za-z0-9\-._~]+$")
_VERIFIER_MIN = 43
_VERIFIER_MAX = 128


def verify_pkce(code_verifier: str, code_challenge: str, method: str) -> None:
    """
    Verify a PKCE code_verifier against the stored code_challenge.

    Raises ValueError with a descriptive message on any failure:
    - method is not 'S256'
    - code_verifier is empty, too short, too long, or contains reserved chars
    - sha256(base64url_nopad(code_verifier)) != code_challenge

    On success, returns None.  The caller may proceed with the token exchange.
    """
    # 1. Method check — S256 ONLY.  Reject 'plain' explicitly.
    if method != "S256":
        raise ValueError(
            f"pkce_method_unsupported: only S256 is supported, got {method!r}; "
            "plain method is rejected by design"
        )

    # 2. Verifier format check (RFC 7636 §4.1).
    if not code_verifier:
        raise ValueError(
            "pkce_verifier_invalid: code_verifier must not be empty"
        )
    if len(code_verifier) < _VERIFIER_MIN:
        raise ValueError(
            f"pkce_verifier_invalid: code_verifier too short "
            f"(got {len(code_verifier)}, minimum {_VERIFIER_MIN})"
        )
    if len(code_verifier) > _VERIFIER_MAX:
        raise ValueError(
            f"pkce_verifier_invalid: code_verifier too long "
            f"(got {len(code_verifier)}, maximum {_VERIFIER_MAX})"
        )
    if not _VERIFIER_RE.match(code_verifier):
        raise ValueError(
            "pkce_verifier_invalid: code_verifier contains characters outside "
            "RFC 7636 unreserved set [A-Za-z0-9-._~]"
        )

    # 3. Compute expected challenge: BASE64URL(SHA256(ASCII(verifier))), no padding.
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    expected_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

    # 4. Timing-safe compare.
    if not hmac.compare_digest(expected_challenge, code_challenge):
        raise ValueError(
            "pkce_mismatch: code_verifier does not match stored code_challenge"
        )
