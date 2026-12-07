"""Security helpers for OAuth token encryption at rest and CSRF state signing."""

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import settings


def _derive_fernet_key(secret: str) -> bytes:
    """Derive a deterministic 32-byte URL-safe base64 Fernet key from a secret string."""
    digest = hashlib.sha256(secret.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


def _get_fernet(encryption_key: str | None = None) -> Fernet:
    """Build a Fernet instance from ``TOKEN_ENCRYPTION_KEY`` or ``SECRET_KEY``."""
    raw_key = encryption_key if encryption_key is not None else settings.TOKEN_ENCRYPTION_KEY
    if raw_key:
        try:
            return Fernet(raw_key.encode("utf-8"))
        except ValueError:
            return Fernet(_derive_fernet_key(raw_key))
    return Fernet(_derive_fernet_key(settings.SECRET_KEY))


def encrypt_secret(plaintext: str, *, encryption_key: str | None = None) -> str:
    """Encrypt a sensitive credential string using Fernet symmetric encryption."""
    token_bytes = _get_fernet(encryption_key).encrypt(plaintext.encode("utf-8"))
    return token_bytes.decode("utf-8")


def decrypt_secret(ciphertext: str, *, encryption_key: str | None = None) -> str:
    """Decrypt a Fernet-encrypted credential string."""
    try:
        plain_bytes = _get_fernet(encryption_key).decrypt(ciphertext.encode("utf-8"))
    except InvalidToken as exc:
        raise ValueError("Invalid or corrupted encrypted token.") from exc
    return plain_bytes.decode("utf-8")


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(f"{data}{padding}".encode("ascii"))


def _sign_bytes(payload_b64: str, signing_key: str) -> str:
    sig = hmac.new(
        signing_key.encode("utf-8"),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return _b64url_encode(sig)


def create_oauth_state(
    payload: dict[str, Any],
    *,
    ttl_seconds: int = 600,
    signing_key: str | None = None,
) -> str:
    """Create a signed, expiring OAuth CSRF state token."""
    now = int(time.time())
    body = {
        **payload,
        "iat": now,
        "exp": now + ttl_seconds,
        "nonce": secrets.token_urlsafe(16),
    }
    raw_json = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64url_encode(raw_json)
    sig_b64 = _sign_bytes(payload_b64, signing_key or settings.SECRET_KEY)
    return f"{payload_b64}.{sig_b64}"


def verify_oauth_state(
    state_token: str,
    *,
    signing_key: str | None = None,
) -> dict[str, Any]:
    """Verify signature and expiration of an OAuth CSRF state token and return its payload."""
    if "." not in state_token:
        raise ValueError("Malformed OAuth state token.")

    payload_b64, sig_b64 = state_token.split(".", maxsplit=1)
    expected_sig = _sign_bytes(payload_b64, signing_key or settings.SECRET_KEY)
    if not hmac.compare_digest(sig_b64, expected_sig):
        raise ValueError("Invalid OAuth state signature.")

    try:
        decoded = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("Corrupted OAuth state payload.") from exc

    if not isinstance(decoded, dict):
        raise ValueError("OAuth state payload must be a JSON object.")

    exp = decoded.get("exp")
    if not isinstance(exp, int) or exp < int(time.time()):
        raise ValueError("OAuth state token has expired.")

    return decoded
