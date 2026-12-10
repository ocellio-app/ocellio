import pytest
from cryptography.fernet import Fernet

from ocellio import crypto
from ocellio.settings import settings


def test_encrypt_decrypt_roundtrip(monkeypatch):
    monkeypatch.setattr(settings, "webhook_enc_key", Fernet.generate_key().decode())
    ct = crypto.encrypt("super-secret-hmac")
    assert isinstance(ct, bytes)
    assert ct != b"super-secret-hmac"
    assert crypto.decrypt(ct) == "super-secret-hmac"


def test_missing_key_raises(monkeypatch):
    monkeypatch.setattr(settings, "webhook_enc_key", "")
    with pytest.raises(crypto.WebhookCryptoError):
        crypto.encrypt("x")


def test_undecryptable_ciphertext_raises(monkeypatch):
    monkeypatch.setattr(settings, "webhook_enc_key", Fernet.generate_key().decode())
    with pytest.raises(crypto.WebhookCryptoError):
        crypto.decrypt(b"not-a-valid-fernet-token")
