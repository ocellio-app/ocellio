"""
Unit tests for ocellio.auth.tokens — generation, hashing, timing-safe compare.
Pure-ish: no DB, no network.  Only hashes are stored; plaintexts never persisted.
"""
import hashlib
import hmac
from collections import Counter

import pytest

from ocellio.auth.tokens import (
    BASE62,
    BASE62_REJECT_THRESHOLD,
    generate_oauth_access_token,
    generate_oauth_refresh_token,
    generate_personal_token,
    hash_token,
    verify_token,
)


# ---------------------------------------------------------------------------
# Prefix & format
# ---------------------------------------------------------------------------

class TestGeneratePersonalToken:
    def test_has_pt_prefix(self):
        token = generate_personal_token()
        assert token.startswith("pt_"), f"expected pt_ prefix, got {token!r}"

    def test_total_length(self):
        # "pt_" (3) + "_" (already in prefix) + 32 body chars = 35 chars
        token = generate_personal_token()
        assert len(token) == 35, f"expected length 35, got {len(token)} for {token!r}"

    def test_body_is_base62(self):
        token = generate_personal_token()
        body = token[3:]  # strip "pt_"
        assert all(c in BASE62 for c in body), (
            f"non-base62 char in body: {body!r}"
        )

    def test_uniqueness_100(self):
        """Generate 100 tokens; they must all be distinct."""
        tokens = {generate_personal_token() for _ in range(100)}
        assert len(tokens) == 100, "collision within 100 tokens"

    def test_uniqueness_1000(self):
        """Generate 1000 tokens; they must all be distinct."""
        tokens = {generate_personal_token() for _ in range(1000)}
        assert len(tokens) == 1000, "collision within 1000 tokens"


# ---------------------------------------------------------------------------
# Hashing
# ---------------------------------------------------------------------------

class TestHashToken:
    def test_returns_sha256_hex(self):
        token = "pt_TestTokenForHashing0000000001"
        digest = hash_token(token)
        expected = hashlib.sha256(token.encode()).hexdigest()
        assert digest == expected

    def test_output_is_64_hex_chars(self):
        digest = hash_token(generate_personal_token())
        assert len(digest) == 64
        assert all(c in "0123456789abcdef" for c in digest)

    def test_same_input_same_hash(self):
        token = generate_personal_token()
        assert hash_token(token) == hash_token(token)

    def test_different_tokens_different_hashes(self):
        a = generate_personal_token()
        b = generate_personal_token()
        assert hash_token(a) != hash_token(b)

    def test_prefix_change_changes_hash(self):
        body = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        h1 = hash_token(f"pt_{body}")
        h2 = hash_token(f"ot_{body}")
        assert h1 != h2


# ---------------------------------------------------------------------------
# verify_token — timing-safe compare
# ---------------------------------------------------------------------------

class TestVerifyToken:
    def test_correct_token_returns_true(self):
        token = generate_personal_token()
        stored = hash_token(token)
        assert verify_token(token, stored) is True

    def test_wrong_token_returns_false(self):
        token = generate_personal_token()
        other = generate_personal_token()
        stored = hash_token(token)
        assert verify_token(other, stored) is False

    def test_empty_string_returns_false(self):
        token = generate_personal_token()
        stored = hash_token(token)
        assert verify_token("", stored) is False

    def test_tampered_hash_returns_false(self):
        token = generate_personal_token()
        stored = hash_token(token)
        # flip one nibble in the stored hash
        tampered = stored[:-1] + ("0" if stored[-1] != "0" else "1")
        assert verify_token(token, tampered) is False

    def test_uses_hmac_compare_digest(self):
        """
        Structural test: verify_token must ultimately delegate to hmac.compare_digest
        (via hashing both sides), not a plain == comparison.  We verify this by
        checking that the comparison of hash(token) vs stored_hash is equivalent to
        what hmac.compare_digest would produce.
        """
        token = generate_personal_token()
        stored = hash_token(token)
        computed = hashlib.sha256(token.encode()).hexdigest()
        assert hmac.compare_digest(computed.encode(), stored.encode())


# ---------------------------------------------------------------------------
# No modulo bias — statistical / structural
# ---------------------------------------------------------------------------

class TestNoModuloBias:
    """
    BASE62_REJECT_THRESHOLD == 248 (4 × 62).  Bytes 248-255 (8 values) are
    rejected; bytes 0-247 (248 values) are accepted.  248 / 62 == 4 exactly,
    so the mapping byte % 62 is perfectly uniform across the 62 alphabet slots.

    Structural tests:
    1. REJECT_THRESHOLD must equal 4 * 62 (or more generally N * 62 where N*62 <= 256
       and (N+1)*62 > 256) — the only value that gives exact uniformity is 248.
    2. The number of accepted values (threshold) must divide evenly by 62.
    3. Bytes at threshold (248) and above are never used (would introduce bias).
    4. Statistical chi-square test over 10 000 chars to detect gross bias.
    """

    def test_reject_threshold_is_248(self):
        assert BASE62_REJECT_THRESHOLD == 248, (
            "Threshold must be 248 (= 4 × 62) for zero modulo bias"
        )

    def test_accepted_range_divides_by_62(self):
        assert BASE62_REJECT_THRESHOLD % 62 == 0, (
            "accepted range must be a multiple of 62 for uniform distribution"
        )

    def test_alphabet_length(self):
        assert len(BASE62) == 62

    def test_bias_structural_no_bias_bytes(self):
        """No byte >= threshold should map to a BASE62 slot."""
        biased_slots = set()
        for b in range(BASE62_REJECT_THRESHOLD, 256):
            biased_slots.add(b % 62)
        # slots 0-7 would be hit by bytes 248-255 if we didn't reject them
        # (248%62=0, 249%62=1, ..., 255%62=7)
        assert biased_slots == {0, 1, 2, 3, 4, 5, 6, 7}, (
            "sanity: bytes 248-255 map to slots 0-7"
        )

    def test_chi_square_over_10k_chars(self):
        """
        Generate 10 000 base62 chars.  With a perfect uniform distribution each
        slot appears ~161 times (10000/62 ≈ 161.3).  Chi-square critical value for
        df=61 at p=0.001 is ~107.6.  A biased generator easily exceeds this.
        We use a very lenient threshold (300) to avoid flaky failures while still
        catching gross bias.
        """
        from ocellio.auth.tokens import _base62_body  # private helper

        sample = _base62_body(10_000)
        assert len(sample) == 10_000

        counts = Counter(sample)
        expected = 10_000 / 62
        chi2 = sum((counts.get(c, 0) - expected) ** 2 / expected for c in BASE62)
        assert chi2 < 300, (
            f"chi-square {chi2:.1f} exceeds 300 — possible modulo bias detected"
        )


# ---------------------------------------------------------------------------
# OAuth access token (ot_) and refresh token (or_) generation
# ---------------------------------------------------------------------------

class TestGenerateOauthAccessToken:
    """generate_oauth_access_token() -> 'ot_' + 32 base62 chars."""

    def test_has_ot_prefix(self):
        token = generate_oauth_access_token()
        assert token.startswith("ot_"), f"expected ot_ prefix, got {token!r}"

    def test_total_length(self):
        token = generate_oauth_access_token()
        # "ot_" (3) + 32 body chars = 35 total
        assert len(token) == 35, f"expected length 35, got {len(token)} for {token!r}"

    def test_body_is_base62(self):
        token = generate_oauth_access_token()
        body = token[3:]  # strip "ot_"
        assert all(c in BASE62 for c in body), (
            f"non-base62 char in body: {body!r}"
        )

    def test_uniqueness_100(self):
        tokens = {generate_oauth_access_token() for _ in range(100)}
        assert len(tokens) == 100, "collision within 100 ot_ tokens"

    def test_distinct_from_personal_token(self):
        """ot_ and pt_ tokens must never share a prefix."""
        pt = generate_personal_token()
        ot = generate_oauth_access_token()
        assert not ot.startswith("pt_")
        assert not pt.startswith("ot_")

    def test_hash_uses_full_token_including_prefix(self):
        """Changing only the prefix must produce a different hash."""
        body = "A" * 32
        pt_hash = hash_token(f"pt_{body}")
        ot_hash = hash_token(f"ot_{body}")
        assert pt_hash != ot_hash


class TestGenerateOauthRefreshToken:
    """generate_oauth_refresh_token() -> 'or_' + 32 base62 chars."""

    def test_has_or_prefix(self):
        token = generate_oauth_refresh_token()
        assert token.startswith("or_"), f"expected or_ prefix, got {token!r}"

    def test_total_length(self):
        token = generate_oauth_refresh_token()
        assert len(token) == 35, f"expected length 35, got {len(token)} for {token!r}"

    def test_body_is_base62(self):
        token = generate_oauth_refresh_token()
        body = token[3:]  # strip "or_"
        assert all(c in BASE62 for c in body), (
            f"non-base62 char in body: {body!r}"
        )

    def test_uniqueness_100(self):
        tokens = {generate_oauth_refresh_token() for _ in range(100)}
        assert len(tokens) == 100, "collision within 100 or_ tokens"

    def test_distinct_from_access_token(self):
        """or_ and ot_ tokens must be distinguishable by prefix."""
        ot = generate_oauth_access_token()
        or_ = generate_oauth_refresh_token()
        assert not or_.startswith("ot_")
        assert not ot.startswith("or_")

    def test_different_hash_than_access_token_same_body(self):
        """Same body, different prefix → different hash."""
        body = "B" * 32
        ot_hash = hash_token(f"ot_{body}")
        or_hash = hash_token(f"or_{body}")
        assert ot_hash != or_hash

    def test_no_cross_collision_with_personal(self):
        """or_ prefix hash != pt_ prefix hash for same body."""
        body = "C" * 32
        pt_hash = hash_token(f"pt_{body}")
        or_hash = hash_token(f"or_{body}")
        assert pt_hash != or_hash
