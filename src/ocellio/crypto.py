"""Symmetric encryption for at-rest webhook signing secrets (Fernet).

GitHub HMAC verification needs the plaintext secret, so a github webhook secret
cannot be hashed like a bearer token — it is encrypted with a dedicated key
(OCELLIO_WEBHOOK_ENC_KEY) and decrypted only to verify an inbound delivery.
The key is NEVER logged, committed, or written to the graph."""
from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken

from ocellio.settings import settings


class WebhookCryptoError(Exception):
    """Key missing/invalid, or a ciphertext could not be decrypted."""


def _fernet() -> Fernet:
    key = settings.webhook_enc_key
    if not key:
        raise WebhookCryptoError("OCELLIO_WEBHOOK_ENC_KEY is not set")
    try:
        return Fernet(key.encode() if isinstance(key, str) else key)
    except Exception as exc:  # noqa: BLE001 — invalid key format is fail-closed
        raise WebhookCryptoError(f"invalid webhook encryption key: {exc}") from exc


def encrypt(plaintext: str) -> bytes:
    return _fernet().encrypt(plaintext.encode())


def decrypt(token: bytes) -> str:
    try:
        return _fernet().decrypt(token).decode()
    except InvalidToken as exc:
        raise WebhookCryptoError("could not decrypt webhook secret") from exc
