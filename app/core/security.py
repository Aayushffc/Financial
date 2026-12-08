"""Security helpers for OAuth token encryption at rest and CSRF state signing."""

import base64
import hashlib
import hmac
import json
import secrets
import time
import uuid
from typing import Any

import jwt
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
    except ValueError as exc:
        raise ValueError("Corrupted OAuth state payload.") from exc

    if not isinstance(decoded, dict):
        raise ValueError("OAuth state payload must be a JSON object.")

    exp = decoded.get("exp")
    if not isinstance(exp, int) or exp < int(time.time()):
        raise ValueError("OAuth state token has expired.")

    return decoded


def hash_password(password: str) -> str:
    """Hash a user password using scrypt with a per-password 16-byte random salt."""
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=2**14,
        r=8,
        p=1,
        dklen=32,
    )
    return f"scrypt${_b64url_encode(salt)}${_b64url_encode(derived)}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored scrypt hash in constant time."""
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != "scrypt":
        return False
    try:
        salt = _b64url_decode(parts[1])
        expected = _b64url_decode(parts[2])
    except ValueError:
        return False
    candidate = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=2**14,
        r=8,
        p=1,
        dklen=len(expected),
    )
    return hmac.compare_digest(candidate, expected)


def _derive_jwt_key(signing_key: str | None = None) -> bytes:
    """Derive a 32-byte domain-separated HMAC-SHA256 key satisfying RFC 7518."""
    secret = signing_key or settings.SECRET_KEY
    return hashlib.sha256(f"finsight-jwt:{secret}".encode()).digest()


def create_access_token(
    *,
    user_id: uuid.UUID,
    email: str,
    expires_minutes: int | None = None,
    signing_key: str | None = None,
) -> tuple[str, int]:
    """Create a signed HS256 JWT access token and return ``(token, expires_in_seconds)``."""
    ttl_minutes = expires_minutes if expires_minutes is not None else settings.JWT_EXPIRE_MINUTES
    expires_in = max(60, ttl_minutes * 60)
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": str(user_id),
        "email": email.strip().lower(),
        "iat": now,
        "exp": now + expires_in,
        "type": "access",
    }
    token = jwt.encode(payload, _derive_jwt_key(signing_key), algorithm="HS256")
    return token, expires_in


def verify_access_token(
    token: str,
    *,
    signing_key: str | None = None,
) -> dict[str, Any]:
    """Decode and validate a signed FinSight JWT access token."""
    try:
        decoded = jwt.decode(
            token,
            _derive_jwt_key(signing_key),
            algorithms=["HS256"],
        )
    except jwt.ExpiredSignatureError as exc:
        raise ValueError("Access token has expired.") from exc
    except jwt.InvalidTokenError as exc:
        raise ValueError("Invalid access token.") from exc

    if not isinstance(decoded, dict) or decoded.get("type") != "access" or "sub" not in decoded:
        raise ValueError("Invalid access token payload.")
    return decoded
