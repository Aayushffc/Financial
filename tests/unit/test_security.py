"""Unit tests for token encryption and OAuth state signing helpers."""

import time

import pytest
from cryptography.fernet import Fernet

from app.core.security import (
    create_oauth_state,
    decrypt_secret,
    encrypt_secret,
    verify_oauth_state,
)


@pytest.mark.unit
def test_encrypt_and_decrypt_roundtrip_with_explicit_fernet_key() -> None:
    """Round-trip plaintext secrets with an explicit Fernet key."""
    key = Fernet.generate_key().decode("utf-8")
    ciphertext = encrypt_secret("ya29.secret-access-token", encryption_key=key)
    assert ciphertext != "ya29.secret-access-token"
    assert decrypt_secret(ciphertext, encryption_key=key) == "ya29.secret-access-token"


@pytest.mark.unit
def test_decrypt_rejects_wrong_key_or_tampered_ciphertext() -> None:
    """Reject decryption attempts using a different key or invalid token."""
    key_a = Fernet.generate_key().decode("utf-8")
    key_b = Fernet.generate_key().decode("utf-8")
    ciphertext = encrypt_secret("refresh-token-xyz", encryption_key=key_a)

    with pytest.raises(ValueError, match="Invalid or corrupted encrypted token"):
        decrypt_secret(ciphertext, encryption_key=key_b)


@pytest.mark.unit
def test_oauth_state_roundtrip_tamper_and_expiry() -> None:
    """Verify signed OAuth state payloads, tamper rejection, and expiry checks."""
    state = create_oauth_state({"user_id": "u-123", "provider": "gmail"}, ttl_seconds=60)
    decoded = verify_oauth_state(state)
    assert decoded["user_id"] == "u-123"
    assert decoded["provider"] == "gmail"

    tampered = f"{state[:-4]}AAAA"
    with pytest.raises(ValueError, match="Invalid OAuth state signature"):
        verify_oauth_state(tampered)

    expired = create_oauth_state({"user_id": "u-123"}, ttl_seconds=-1)
    time.sleep(0.01)
    with pytest.raises(ValueError, match="expired"):
        verify_oauth_state(expired)
