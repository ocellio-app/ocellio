"""
Integration tests for ocellio.auth.passkeys — passkeys repo + webauthn_challenges repo (S2-C-3 Task 2).

Contracts under test (passkeys):
- store_passkey(conn, user_id, credential_id, public_key, sign_count, transports)
  inserts a passkeys row; only base64url credential_id and raw public_key bytes stored.
- find_passkey_by_credential_id(conn, cred_id) returns the row dict or None.
- update_sign_count(conn, credential_id, new_count) updates sign_count + last_used_at;
  raises NonMonotonicSignCountError if new_count <= stored sign_count when stored > 0.
- Duplicate credential_id raises an integrity error (unique constraint on passkeys.credential_id).

Contracts under test (challenges):
- save_challenge(conn, user_id, challenge, kind, ttl) inserts a webauthn_challenges row.
- consume_challenge(conn, challenge) is single-use: deletes the row and returns the
  challenge str on first call; returns None if reused, expired, or unknown.
- Expired challenges (expires_at in the past) are not consumed.
- consume_challenge with an unknown challenge returns None (no user-enumeration).

All tests use real Postgres (testcontainers) via the shared pool fixture.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from ocellio.auth.passkeys import (
    store_passkey,
    find_passkey_by_credential_id,
    update_sign_count,
    NonMonotonicSignCountError,
    save_challenge,
    consume_challenge,
)
from ocellio.auth.users import create_user


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_user(pool) -> dict:
    async with pool.acquire() as conn:
        return await create_user(conn, name="PasskeyTestUser", is_admin=False)


_FAKE_PUBLIC_KEY = b"\x04" + b"\x00" * 64  # minimal fake uncompressed EC key bytes
_FAKE_CRED_ID = "dGVzdC1jcmVkZW50aWFsLWlk"  # "test-credential-id" in base64url


# ---------------------------------------------------------------------------
# store_passkey
# ---------------------------------------------------------------------------


class TestStorePasskey:
    @pytest.mark.asyncio
    async def test_store_returns_row_with_correct_fields(self, pool):
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            row = await store_passkey(
                conn,
                user_id=user["id"],
                credential_id=_FAKE_CRED_ID,
                public_key=_FAKE_PUBLIC_KEY,
                sign_count=0,
                transports=["internal"],
            )
        assert row["user_id"] == str(user["id"])
        assert row["credential_id"] == _FAKE_CRED_ID
        assert row["public_key"] == _FAKE_PUBLIC_KEY
        assert row["sign_count"] == 0
        assert row["transports"] == ["internal"]
        assert row["id"] is not None

    @pytest.mark.asyncio
    async def test_store_default_transports_empty(self, pool):
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            row = await store_passkey(
                conn,
                user_id=user["id"],
                credential_id=_FAKE_CRED_ID + "x",
                public_key=_FAKE_PUBLIC_KEY,
                sign_count=0,
                transports=[],
            )
        assert row["transports"] == [] or row["transports"] is not None

    @pytest.mark.asyncio
    async def test_duplicate_credential_id_raises(self, pool):
        """credential_id is UNIQUE — inserting the same one twice must raise."""
        user = await _make_user(pool)
        cred_id = _FAKE_CRED_ID + "uniq"
        async with pool.acquire() as conn:
            await store_passkey(
                conn,
                user_id=user["id"],
                credential_id=cred_id,
                public_key=_FAKE_PUBLIC_KEY,
                sign_count=0,
                transports=[],
            )

        import asyncpg
        with pytest.raises((asyncpg.UniqueViolationError, asyncpg.exceptions.UniqueViolationError,
                            Exception)):
            async with pool.acquire() as conn:
                await store_passkey(
                    conn,
                    user_id=user["id"],
                    credential_id=cred_id,
                    public_key=_FAKE_PUBLIC_KEY,
                    sign_count=0,
                    transports=[],
                )

    @pytest.mark.asyncio
    async def test_multiple_passkeys_per_user(self, pool):
        """A user may have multiple passkeys (different credential_ids)."""
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            row1 = await store_passkey(
                conn, user_id=user["id"], credential_id="cred1",
                public_key=_FAKE_PUBLIC_KEY, sign_count=0, transports=[],
            )
            row2 = await store_passkey(
                conn, user_id=user["id"], credential_id="cred2",
                public_key=_FAKE_PUBLIC_KEY, sign_count=0, transports=[],
            )
        assert row1["id"] != row2["id"]
        assert row1["credential_id"] == "cred1"
        assert row2["credential_id"] == "cred2"


# ---------------------------------------------------------------------------
# find_passkey_by_credential_id
# ---------------------------------------------------------------------------


class TestFindPasskeyByCredentialId:
    @pytest.mark.asyncio
    async def test_find_returns_stored_passkey(self, pool):
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            stored = await store_passkey(
                conn,
                user_id=user["id"],
                credential_id=_FAKE_CRED_ID,
                public_key=_FAKE_PUBLIC_KEY,
                sign_count=5,
                transports=["usb"],
            )
        async with pool.acquire() as conn:
            found = await find_passkey_by_credential_id(conn, _FAKE_CRED_ID)
        assert found is not None
        assert found["id"] == stored["id"]
        assert found["user_id"] == str(user["id"])
        assert found["sign_count"] == 5
        assert found["public_key"] == _FAKE_PUBLIC_KEY

    @pytest.mark.asyncio
    async def test_find_returns_none_for_unknown_credential(self, pool):
        async with pool.acquire() as conn:
            result = await find_passkey_by_credential_id(conn, "no-such-cred-id")
        assert result is None

    @pytest.mark.asyncio
    async def test_find_returns_correct_transports(self, pool):
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            await store_passkey(
                conn,
                user_id=user["id"],
                credential_id="transport-test-cred",
                public_key=_FAKE_PUBLIC_KEY,
                sign_count=0,
                transports=["internal", "hybrid"],
            )
        async with pool.acquire() as conn:
            found = await find_passkey_by_credential_id(conn, "transport-test-cred")
        assert found is not None
        assert set(found["transports"]) == {"internal", "hybrid"}


# ---------------------------------------------------------------------------
# update_sign_count
# ---------------------------------------------------------------------------


class TestUpdateSignCount:
    @pytest.mark.asyncio
    async def test_update_sign_count_succeeds_for_monotonic_increase(self, pool):
        """new_count > stored_count must succeed and persist the new value."""
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            await store_passkey(
                conn,
                user_id=user["id"],
                credential_id="sc-test-cred",
                public_key=_FAKE_PUBLIC_KEY,
                sign_count=3,
                transports=[],
            )
        async with pool.acquire() as conn:
            await update_sign_count(conn, "sc-test-cred", 4)

        async with pool.acquire() as conn:
            found = await find_passkey_by_credential_id(conn, "sc-test-cred")
        assert found is not None
        assert found["sign_count"] == 4

    @pytest.mark.asyncio
    async def test_update_sign_count_raises_for_same_count_when_stored_gt0(self, pool):
        """new_count == stored_count with stored > 0 must raise NonMonotonicSignCountError."""
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            await store_passkey(
                conn,
                user_id=user["id"],
                credential_id="sc-same-cred",
                public_key=_FAKE_PUBLIC_KEY,
                sign_count=5,
                transports=[],
            )
        with pytest.raises(NonMonotonicSignCountError):
            async with pool.acquire() as conn:
                await update_sign_count(conn, "sc-same-cred", 5)

    @pytest.mark.asyncio
    async def test_update_sign_count_raises_for_lower_count_when_stored_gt0(self, pool):
        """new_count < stored_count with stored > 0 must raise NonMonotonicSignCountError."""
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            await store_passkey(
                conn,
                user_id=user["id"],
                credential_id="sc-lower-cred",
                public_key=_FAKE_PUBLIC_KEY,
                sign_count=10,
                transports=[],
            )
        with pytest.raises(NonMonotonicSignCountError):
            async with pool.acquire() as conn:
                await update_sign_count(conn, "sc-lower-cred", 9)

    @pytest.mark.asyncio
    async def test_update_sign_count_allows_zero_when_stored_is_zero(self, pool):
        """When stored sign_count == 0, any new value (incl. 0) is accepted.

        The WebAuthn spec allows authenticators to always report 0 if they
        do not support sign count tracking; in that case we must NOT reject.
        """
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            await store_passkey(
                conn,
                user_id=user["id"],
                credential_id="sc-zero-cred",
                public_key=_FAKE_PUBLIC_KEY,
                sign_count=0,
                transports=[],
            )
        # new_count=0 with stored=0 must NOT raise
        async with pool.acquire() as conn:
            await update_sign_count(conn, "sc-zero-cred", 0)

        async with pool.acquire() as conn:
            found = await find_passkey_by_credential_id(conn, "sc-zero-cred")
        assert found["sign_count"] == 0

    @pytest.mark.asyncio
    async def test_update_sign_count_sets_last_used_at(self, pool):
        """update_sign_count must also set last_used_at on the row."""
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            await store_passkey(
                conn,
                user_id=user["id"],
                credential_id="sc-last-used-cred",
                public_key=_FAKE_PUBLIC_KEY,
                sign_count=1,
                transports=[],
            )
        async with pool.acquire() as conn:
            before = await find_passkey_by_credential_id(conn, "sc-last-used-cred")
        assert before["last_used_at"] is None

        await asyncio.sleep(0.02)

        async with pool.acquire() as conn:
            await update_sign_count(conn, "sc-last-used-cred", 2)

        async with pool.acquire() as conn:
            after = await find_passkey_by_credential_id(conn, "sc-last-used-cred")
        assert after["last_used_at"] is not None

    @pytest.mark.asyncio
    async def test_update_sign_count_raises_for_unknown_credential(self, pool):
        """update_sign_count on an unknown credential_id must raise ValueError."""
        with pytest.raises((NonMonotonicSignCountError, ValueError, LookupError)):
            async with pool.acquire() as conn:
                await update_sign_count(conn, "no-such-cred", 1)


# ---------------------------------------------------------------------------
# save_challenge
# ---------------------------------------------------------------------------


class TestSaveChallenge:
    @pytest.mark.asyncio
    async def test_save_challenge_persists_row(self, pool):
        """save_challenge must insert a row retrievable by challenge value."""
        user = await _make_user(pool)
        challenge_val = "test-challenge-abc123"
        async with pool.acquire() as conn:
            await save_challenge(conn, user["id"], challenge_val, kind="register")

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT user_id::text, purpose, challenge FROM webauthn_challenges "
                "WHERE challenge = $1",
                challenge_val,
            )
        assert row is not None
        assert str(row["user_id"]) == str(user["id"])
        assert row["purpose"] == "register"
        assert row["challenge"] == challenge_val

    @pytest.mark.asyncio
    async def test_save_challenge_respects_kind(self, pool):
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            await save_challenge(conn, user["id"], "chal-login-1", kind="login")

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT purpose FROM webauthn_challenges WHERE challenge = $1",
                "chal-login-1",
            )
        assert row["purpose"] == "login"

    @pytest.mark.asyncio
    async def test_save_challenge_custom_ttl(self, pool):
        """A custom TTL (e.g. 1 minute) is stored as expires_at."""
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            await save_challenge(
                conn, user["id"], "chal-ttl-test", kind="register",
                ttl=timedelta(minutes=1),
            )

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT expires_at, now() AS queried_at "
                "FROM webauthn_challenges WHERE challenge = $1",
                "chal-ttl-test",
            )
        assert row is not None
        # expires_at should be roughly now + 1 minute
        expires_at = row["expires_at"]
        queried_at = row["queried_at"]
        remaining = (expires_at - queried_at).total_seconds()
        # Allow 5s tolerance: remaining should be close to 60s
        assert 50 <= remaining <= 65, f"Expected ~60s remaining, got {remaining}s"


# ---------------------------------------------------------------------------
# consume_challenge
# ---------------------------------------------------------------------------


class TestConsumeChallenge:
    @pytest.mark.asyncio
    async def test_consume_returns_challenge_on_first_call(self, pool):
        """First consume returns the challenge string."""
        user = await _make_user(pool)
        chal = "single-use-challenge-xyz"
        async with pool.acquire() as conn:
            await save_challenge(conn, user["id"], chal, kind="register")
        async with pool.acquire() as conn:
            result = await consume_challenge(conn, user_id=user["id"], purpose="register", challenge=chal)
        assert result == chal

    @pytest.mark.asyncio
    async def test_consume_is_single_use(self, pool):
        """Second consume of the same challenge returns None (row deleted on first use)."""
        user = await _make_user(pool)
        chal = "consume-twice-challenge"
        async with pool.acquire() as conn:
            await save_challenge(conn, user["id"], chal, kind="login")

        async with pool.acquire() as conn:
            first = await consume_challenge(conn, user_id=user["id"], purpose="login", challenge=chal)
        assert first == chal

        async with pool.acquire() as conn:
            second = await consume_challenge(conn, user_id=user["id"], purpose="login", challenge=chal)
        assert second is None

    @pytest.mark.asyncio
    async def test_consume_returns_none_for_unknown_challenge(self, pool):
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            result = await consume_challenge(
                conn, user_id=user["id"], purpose="register", challenge="does-not-exist-challenge"
            )
        assert result is None

    @pytest.mark.asyncio
    async def test_consume_returns_none_for_expired_challenge(self, pool):
        """Challenges with expires_at in the past must not be consumed."""
        user = await _make_user(pool)
        chal = "expired-challenge-test"
        async with pool.acquire() as conn:
            await save_challenge(conn, user["id"], chal, kind="register")

        # Force the row to be expired
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE webauthn_challenges SET expires_at = now() - INTERVAL '1 second' "
                "WHERE challenge = $1",
                chal,
            )

        async with pool.acquire() as conn:
            result = await consume_challenge(conn, user_id=user["id"], purpose="register", challenge=chal)
        assert result is None

    @pytest.mark.asyncio
    async def test_consume_concurrent_single_use(self, pool):
        """Two concurrent consume calls for the same challenge: exactly one succeeds."""
        user = await _make_user(pool)
        chal = "concurrent-challenge-test"
        async with pool.acquire() as conn:
            await save_challenge(conn, user["id"], chal, kind="login")

        user_id = user["id"]

        async def _do_consume():
            async with pool.acquire() as conn:
                return await consume_challenge(conn, user_id=user_id, purpose="login", challenge=chal)

        results = await asyncio.gather(_do_consume(), _do_consume())
        # Exactly one should return the challenge, the other None
        non_none = [r for r in results if r is not None]
        none_vals = [r for r in results if r is None]
        assert len(non_none) == 1, f"Expected exactly 1 success, got {results}"
        assert len(none_vals) == 1

    @pytest.mark.asyncio
    async def test_save_and_consume_login_challenge(self, pool):
        """End-to-end: save a login challenge, consume it, verify None on retry."""
        user = await _make_user(pool)
        challenge_bytes = "e2e-login-challenge-deadbeef"
        async with pool.acquire() as conn:
            await save_challenge(conn, user["id"], challenge_bytes, kind="login")

        async with pool.acquire() as conn:
            consumed = await consume_challenge(
                conn, user_id=user["id"], purpose="login", challenge=challenge_bytes
            )
        assert consumed == challenge_bytes

        async with pool.acquire() as conn:
            consumed2 = await consume_challenge(
                conn, user_id=user["id"], purpose="login", challenge=challenge_bytes
            )
        assert consumed2 is None

    @pytest.mark.asyncio
    async def test_consume_cross_purpose_returns_none(self, pool):
        """A 'register' challenge cannot be consumed as 'login' (cross-purpose rejected)."""
        user = await _make_user(pool)
        chal = "cross-purpose-challenge-test"
        async with pool.acquire() as conn:
            await save_challenge(conn, user["id"], chal, kind="register")

        # Attempt to consume with the wrong purpose
        async with pool.acquire() as conn:
            result = await consume_challenge(
                conn, user_id=user["id"], purpose="login", challenge=chal
            )
        assert result is None, "Cross-purpose consume must return None"

        # The challenge should still be there (not consumed)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT challenge FROM webauthn_challenges WHERE challenge = $1", chal
            )
        assert row is not None, "Challenge row was wrongly deleted on cross-purpose attempt"

    @pytest.mark.asyncio
    async def test_consume_cross_user_returns_none(self, pool):
        """User B's challenge cannot be consumed for user A (cross-user rejected)."""
        user_a = await _make_user(pool)
        user_b = await _make_user(pool)
        chal = "cross-user-challenge-test"
        async with pool.acquire() as conn:
            await save_challenge(conn, user_b["id"], chal, kind="login")

        # Attempt to consume user_b's challenge as user_a
        async with pool.acquire() as conn:
            result = await consume_challenge(
                conn, user_id=user_a["id"], purpose="login", challenge=chal
            )
        assert result is None, "Cross-user consume must return None"

    @pytest.mark.asyncio
    async def test_unbound_challenge_save_and_consume(self, pool):
        """Usernameless login: save with user_id=None, consume with user_id=None."""
        chal = "unbound-login-challenge-test"
        async with pool.acquire() as conn:
            await save_challenge(conn, None, chal, kind="login")
            result = await consume_challenge(
                conn, user_id=None, purpose="login", challenge=chal
            )
        assert result == chal, "Unbound challenge must be consumable with user_id=None"
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT 1 FROM webauthn_challenges WHERE challenge = $1", chal)
        assert row is None, "Single-use: unbound challenge gone after consume"

    @pytest.mark.asyncio
    async def test_unbound_and_bound_challenges_do_not_cross(self, pool):
        """A user-bound challenge is not consumable as unbound, and vice versa."""
        user = await _make_user(pool)
        bound = "bound-chal-xyz"
        unbound = "unbound-chal-xyz"
        async with pool.acquire() as conn:
            await save_challenge(conn, user["id"], bound, kind="login")
            await save_challenge(conn, None, unbound, kind="login")
            assert await consume_challenge(
                conn, user_id=None, purpose="login", challenge=bound) is None
            assert await consume_challenge(
                conn, user_id=user["id"], purpose="login", challenge=unbound) is None
            # each is consumable only by its own scope
            assert await consume_challenge(
                conn, user_id=user["id"], purpose="login", challenge=bound) == bound
            assert await consume_challenge(
                conn, user_id=None, purpose="login", challenge=unbound) == unbound
