"""
Passkey registration + login through the REAL py_webauthn verification.

Every other passkey test patches verify_registration_response /
verify_authentication_response, so a py_webauthn major upgrade (3.x changed
its cryptography/pyOpenSSL/cbor2 floors) could break the only code that checks
signatures without a single test noticing. These tests drive the HTTP routes
with a software authenticator ("none" attestation) and no patching, for ES256
and EdDSA — py_webauthn 3.x offers EdDSA first, 2.x offered ES256 first:

- register begin → attestation → register finish stores the credential,
- login begin → signed assertion → login finish issues a session,
- a tampered assertion signature and a wrong-origin attestation are rejected,
  which proves the library really verifies instead of passing everything.
"""
from __future__ import annotations

import base64
import hashlib
import json
import struct
from dataclasses import dataclass, field
from typing import Any

import cbor2
import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import FastAPI

from ocellio.auth.passkeys import find_passkey_by_credential_id
from ocellio.auth.sessions import COOKIE_NAME
from ocellio.auth.tokens import _base62_body, hash_token
from ocellio.auth.users import create_user
from ocellio.auth.webauthn_routes import get_pool, router
from ocellio.settings import settings

BASE_URL = "http://testserver"
RP_ID = "testserver"
ORIGIN = "http://testserver"

# Authenticator data flags (WebAuthn §6.1): user present, user verified,
# attested credential data included.
_FLAG_UP = 0x01
_FLAG_UV = 0x04
_FLAG_AT = 0x40


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _client_data(kind: str, challenge_b64: str, origin: str) -> bytes:
    return json.dumps(
        {"type": kind, "challenge": challenge_b64, "origin": origin, "crossOrigin": False}
    ).encode()


@dataclass
class SoftAuthenticator:
    """Minimal platform authenticator: one resident credential (ES256 or EdDSA)."""

    algorithm: str = "ES256"
    credential_id: bytes = b"a36-soft-authenticator-credential"
    sign_count: int = 0
    private_key: ec.EllipticCurvePrivateKey | ed25519.Ed25519PrivateKey = field(init=False)

    def __post_init__(self) -> None:
        if self.algorithm == "ES256":
            self.private_key = ec.generate_private_key(ec.SECP256R1())
        elif self.algorithm == "EdDSA":
            self.private_key = ed25519.Ed25519PrivateKey.generate()
        else:
            raise ValueError(f"unsupported algorithm {self.algorithm!r}")

    def _cose_public_key(self) -> bytes:
        if isinstance(self.private_key, ed25519.Ed25519PrivateKey):
            raw = self.private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
            # COSE_Key: kty=OKP(1), alg=EdDSA(-8), crv=Ed25519(6), x.
            return cbor2.dumps({1: 1, 3: -8, -1: 6, -2: raw})
        numbers = self.private_key.public_key().public_numbers()
        # COSE_Key: kty=EC2(2), alg=ES256(-7), crv=P-256(1), x, y.
        return cbor2.dumps({
            1: 2, 3: -7, -1: 1,
            -2: numbers.x.to_bytes(32, "big"),
            -3: numbers.y.to_bytes(32, "big"),
        })

    def _sign(self, data: bytes) -> bytes:
        if isinstance(self.private_key, ed25519.Ed25519PrivateKey):
            return self.private_key.sign(data)
        return self.private_key.sign(data, ec.ECDSA(hashes.SHA256()))

    def _auth_data(self, rp_id: str, flags: int) -> bytes:
        rp_hash = hashlib.sha256(rp_id.encode()).digest()
        return rp_hash + bytes([flags]) + struct.pack(">I", self.sign_count)

    def attest(self, options: dict[str, Any], origin: str) -> dict[str, Any]:
        """Answer PublicKeyCredentialCreationOptions with a 'none' attestation."""
        attested = (
            bytes(16)  # AAGUID
            + struct.pack(">H", len(self.credential_id))
            + self.credential_id
            + self._cose_public_key()
        )
        auth_data = self._auth_data(options["rp"]["id"], _FLAG_UP | _FLAG_UV | _FLAG_AT)
        attestation_object = cbor2.dumps(
            {"fmt": "none", "attStmt": {}, "authData": auth_data + attested}
        )
        cred_id = _b64url(self.credential_id)
        return {
            "id": cred_id,
            "rawId": cred_id,
            "type": "public-key",
            "response": {
                "clientDataJSON": _b64url(
                    _client_data("webauthn.create", options["challenge"], origin)
                ),
                "attestationObject": _b64url(attestation_object),
                "transports": ["internal"],
            },
            "clientExtensionResults": {},
            "authenticatorAttachment": "platform",
        }

    def assert_(self, options: dict[str, Any], origin: str, user_handle: bytes) -> dict[str, Any]:
        """Answer PublicKeyCredentialRequestOptions with a signed assertion."""
        self.sign_count += 1
        auth_data = self._auth_data(options["rpId"], _FLAG_UP | _FLAG_UV)
        client_data = _client_data("webauthn.get", options["challenge"], origin)
        signature = self._sign(auth_data + hashlib.sha256(client_data).digest())
        cred_id = _b64url(self.credential_id)
        return {
            "id": cred_id,
            "rawId": cred_id,
            "type": "public-key",
            "response": {
                "clientDataJSON": _b64url(client_data),
                "authenticatorData": _b64url(auth_data),
                "signature": _b64url(signature),
                "userHandle": _b64url(user_handle),
            },
            "clientExtensionResults": {},
            "authenticatorAttachment": "platform",
        }


@pytest.fixture
def rp_testserver(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the relying party at the ASGI test host so origins match."""
    monkeypatch.setattr(settings, "rp_id", RP_ID)
    monkeypatch.setattr(settings, "rp_origin", ORIGIN)


def _make_app(pool: Any) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_pool] = lambda: pool
    return app


async def _post(app: FastAPI, path: str, *, body: dict[str, Any],
                cookies: dict[str, str] | None = None,
                headers: dict[str, str] | None = None) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
        return await client.post(path, json=body, cookies=cookies or {},
                                 headers=headers or {})


async def _session_for_new_user(pool: Any) -> tuple[dict[str, Any], str]:
    async with pool.acquire() as conn:
        user = await create_user(conn, name="RealCryptoUser", is_admin=False,
                                 email="real-crypto@test.dev")
        st_token = f"st_{_base62_body(32)}"
        await conn.execute(
            "INSERT INTO user_sessions (user_id, token_hash) VALUES ($1::uuid, $2)",
            user["id"], hash_token(st_token),
        )
    return user, st_token


async def _register(app: FastAPI, st_token: str, authenticator: SoftAuthenticator,
                    origin: str = ORIGIN) -> tuple[httpx.Response, bytes]:
    begin = await _post(app, "/auth/passkey/register/begin", body={},
                        cookies={COOKIE_NAME: st_token})
    assert begin.status_code == 200, begin.text
    options = begin.json()
    csrf = begin.cookies.get("ocellio_csrf", "")
    finish = await _post(
        app, "/auth/passkey/register/finish",
        body=authenticator.attest(options, origin),
        cookies={COOKIE_NAME: st_token, "ocellio_csrf": csrf},
        headers={"X-CSRF-Token": csrf},
    )
    return finish, _unb64url(options["user"]["id"])


async def _login_options(app: FastAPI) -> dict[str, Any]:
    begin = await _post(app, "/auth/passkey/login/begin", body={})
    assert begin.status_code == 200, begin.text
    return begin.json()


ALGORITHMS = pytest.mark.parametrize("algorithm", ["ES256", "EdDSA"])


@ALGORITHMS
@pytest.mark.asyncio
async def test_register_then_login_with_real_verification(pool: Any, rp_testserver: None,
                                                          algorithm: str) -> None:
    app = _make_app(pool)
    user, st_token = await _session_for_new_user(pool)
    authenticator = SoftAuthenticator(algorithm)

    finish, user_handle = await _register(app, st_token, authenticator)
    assert finish.status_code == 200, finish.text
    async with pool.acquire() as conn:
        stored = await find_passkey_by_credential_id(conn, _b64url(authenticator.credential_id))
    assert stored is not None
    assert str(stored["user_id"]) == str(user["id"])

    options = await _login_options(app)
    login = await _post(app, "/auth/passkey/login/finish",
                        body=authenticator.assert_(options, ORIGIN, user_handle))
    assert login.status_code == 200, login.text
    assert login.cookies.get(COOKIE_NAME, "").startswith("st_")
    async with pool.acquire() as conn:
        after = await find_passkey_by_credential_id(conn, _b64url(authenticator.credential_id))
    assert after is not None and after["sign_count"] == authenticator.sign_count


@ALGORITHMS
@pytest.mark.asyncio
async def test_tampered_assertion_signature_is_rejected(pool: Any, rp_testserver: None,
                                                        algorithm: str) -> None:
    app = _make_app(pool)
    _, st_token = await _session_for_new_user(pool)
    authenticator = SoftAuthenticator(algorithm)
    finish, user_handle = await _register(app, st_token, authenticator)
    assert finish.status_code == 200, finish.text

    credential = authenticator.assert_(await _login_options(app), ORIGIN, user_handle)
    signature = bytearray(_unb64url(credential["response"]["signature"]))
    signature[-1] ^= 0x01
    credential["response"]["signature"] = _b64url(bytes(signature))

    login = await _post(app, "/auth/passkey/login/finish", body=credential)
    assert login.status_code == 400, login.text
    assert COOKIE_NAME not in login.cookies


@pytest.mark.asyncio
async def test_attestation_from_foreign_origin_is_rejected(pool: Any,
                                                           rp_testserver: None) -> None:
    app = _make_app(pool)
    _, st_token = await _session_for_new_user(pool)
    authenticator = SoftAuthenticator()

    finish, _ = await _register(app, st_token, authenticator, origin="https://evil.example")
    assert finish.status_code == 400, finish.text
    assert "registration_verification_failed" in finish.text
    async with pool.acquire() as conn:
        stored = await find_passkey_by_credential_id(conn, _b64url(authenticator.credential_id))
    assert stored is None
