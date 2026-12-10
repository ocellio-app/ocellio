"""
Unit tests for ocellio.auth.pkce — PKCE S256 verification.

Locked contracts (RFC 7636 + design spec):
- S256 ONLY: sha256(code_verifier) base64url-encoded (no padding) == code_challenge.
- 'plain' method MUST be rejected.
- Verifier must be 43-128 chars, unreserved ASCII only [A-Za-z0-9\-._~].
- verify_pkce raises ValueError on method != 'S256', malformed verifier, or mismatch.
"""

import base64
import hashlib

import pytest

from ocellio.auth.pkce import verify_pkce


def _make_challenge(verifier: str) -> str:
    """Compute the S256 code_challenge from a verifier (same algo as the client)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


# ---------------------------------------------------------------------------
# Happy path — S256 match
# ---------------------------------------------------------------------------

class TestS256Match:
    def test_valid_short_verifier(self):
        # minimum length: 43 chars
        verifier = "a" * 43
        challenge = _make_challenge(verifier)
        # must not raise
        verify_pkce(verifier, challenge, "S256")

    def test_valid_long_verifier(self):
        # maximum length: 128 chars
        verifier = "B" * 128
        challenge = _make_challenge(verifier)
        verify_pkce(verifier, challenge, "S256")

    def test_valid_mixed_charset(self):
        # unreserved chars: A-Z a-z 0-9 - . _ ~
        verifier = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnop0123456789-._~"
        # pad to min length if needed (already > 43)
        challenge = _make_challenge(verifier)
        verify_pkce(verifier, challenge, "S256")

    def test_method_case_sensitive_uppercase(self):
        # 'S256' is the only accepted value (uppercase)
        verifier = "x" * 43
        challenge = _make_challenge(verifier)
        verify_pkce(verifier, challenge, "S256")


# ---------------------------------------------------------------------------
# S256 mismatch
# ---------------------------------------------------------------------------

class TestS256Mismatch:
    def test_wrong_challenge_raises(self):
        verifier = "c" * 43
        # compute challenge for a DIFFERENT verifier
        wrong_challenge = _make_challenge("d" * 43)
        with pytest.raises(ValueError, match="pkce"):
            verify_pkce(verifier, wrong_challenge, "S256")

    def test_tampered_challenge_raises(self):
        verifier = "e" * 43
        challenge = _make_challenge(verifier)
        # flip one char
        tampered = challenge[:-1] + ("A" if challenge[-1] != "A" else "B")
        with pytest.raises(ValueError, match="pkce"):
            verify_pkce(verifier, tampered, "S256")

    def test_empty_challenge_raises(self):
        verifier = "f" * 43
        with pytest.raises(ValueError):
            verify_pkce(verifier, "", "S256")


# ---------------------------------------------------------------------------
# 'plain' method MUST be rejected
# ---------------------------------------------------------------------------

class TestPlainMethodRejected:
    def test_plain_method_raises(self):
        verifier = "g" * 43
        # even if the challenge matches what 'plain' would use,
        # the method itself must be rejected before any comparison
        with pytest.raises(ValueError, match="[Ss]256|plain|method"):
            verify_pkce(verifier, verifier, "plain")

    def test_plain_lowercase_raises(self):
        verifier = "h" * 43
        with pytest.raises(ValueError):
            verify_pkce(verifier, verifier, "plain")

    def test_unknown_method_raises(self):
        verifier = "i" * 43
        challenge = _make_challenge(verifier)
        with pytest.raises(ValueError):
            verify_pkce(verifier, challenge, "RS256")

    def test_empty_method_raises(self):
        verifier = "j" * 43
        challenge = _make_challenge(verifier)
        with pytest.raises(ValueError):
            verify_pkce(verifier, challenge, "")


# ---------------------------------------------------------------------------
# Malformed verifier — RFC 7636 §4.1
# ---------------------------------------------------------------------------

class TestMalformedVerifier:
    def test_too_short_raises(self):
        # 42 chars — one short of minimum
        verifier = "k" * 42
        challenge = _make_challenge(verifier)
        with pytest.raises(ValueError, match="verifier"):
            verify_pkce(verifier, challenge, "S256")

    def test_too_long_raises(self):
        # 129 chars — one over maximum
        verifier = "l" * 129
        challenge = _make_challenge(verifier)
        with pytest.raises(ValueError, match="verifier"):
            verify_pkce(verifier, challenge, "S256")

    def test_empty_verifier_raises(self):
        with pytest.raises(ValueError, match="verifier"):
            verify_pkce("", "somechallenge", "S256")

    def test_reserved_char_space_raises(self):
        # space is not in unreserved set
        verifier = ("a" * 42) + " "
        challenge = _make_challenge(verifier)
        with pytest.raises(ValueError, match="verifier"):
            verify_pkce(verifier, challenge, "S256")

    def test_reserved_char_plus_raises(self):
        # '+' is not unreserved
        verifier = ("a" * 42) + "+"
        challenge = _make_challenge(verifier)
        with pytest.raises(ValueError, match="verifier"):
            verify_pkce(verifier, challenge, "S256")

    def test_reserved_char_slash_raises(self):
        # '/' is not unreserved
        verifier = ("a" * 42) + "/"
        challenge = _make_challenge(verifier)
        with pytest.raises(ValueError, match="verifier"):
            verify_pkce(verifier, challenge, "S256")

    def test_reserved_char_equals_raises(self):
        # '=' is not unreserved
        verifier = ("a" * 42) + "="
        challenge = _make_challenge(verifier)
        with pytest.raises(ValueError, match="verifier"):
            verify_pkce(verifier, challenge, "S256")
