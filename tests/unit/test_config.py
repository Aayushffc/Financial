"""Unit tests for configuration validation and database URL normalization."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings, normalize_asyncpg_url


@pytest.mark.unit
def test_normalize_asyncpg_url_neon_format() -> None:
    """Convert Neon postgresql:// URLs with sslmode and channel_binding for asyncpg."""
    raw = (
        "postgresql://user:pass@ep-example.aws.neon.tech/finance"
        "?sslmode=require&channel_binding=require"
    )
    expected = "postgresql+asyncpg://user:pass@ep-example.aws.neon.tech/finance?ssl=require"
    assert normalize_asyncpg_url(raw) == expected


@pytest.mark.unit
def test_normalize_asyncpg_url_preserves_asyncpg_and_ssl() -> None:
    """Preserve existing postgresql+asyncpg:// scheme and ssl parameter."""
    raw = "postgresql+asyncpg://user:pass@localhost:5432/finance?ssl=require"
    assert normalize_asyncpg_url(raw) == raw


@pytest.mark.unit
def test_settings_normalize_blank_api_keys_to_none() -> None:
    """Ensure blank or whitespace-only optional keys normalize to None."""
    cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        DATABASE_URL="postgresql://user:pass@localhost:5432/finance",
        TOKEN_ENCRYPTION_KEY="   ",
        GMAIL_CLIENT_ID="",
        GMAIL_CLIENT_SECRET="",
        GROQ_API_KEY=" gsk_test_123 ",
        GEMINI_API_KEY=" gem_test_456 ",
        DEFAULT_CURRENCY="inr",
        LOG_LEVEL="debug",
    )
    assert cfg.TOKEN_ENCRYPTION_KEY is None
    assert cfg.GMAIL_CLIENT_ID is None
    assert cfg.GROQ_API_KEY == "gsk_test_123"
    assert cfg.GEMINI_API_KEY == "gem_test_456"
    assert cfg.EMBEDDING_MODEL == "gemini-embedding-001"
    assert cfg.DEFAULT_CURRENCY == "INR"
    assert cfg.LOG_LEVEL == "DEBUG"


@pytest.mark.unit
def test_settings_reject_invalid_env_values() -> None:
    """Validate database scheme, timezone, currency, Gmail pairing, and prod secret."""
    with pytest.raises(ValidationError, match="DATABASE_URL"):
        Settings(_env_file=None, DATABASE_URL="mysql://localhost/finance")  # type: ignore[call-arg]

    with pytest.raises(ValidationError, match="DEFAULT_TIMEZONE"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            DATABASE_URL="postgresql://localhost/finance",
            DEFAULT_TIMEZONE="Mars/Olympus",
        )

    with pytest.raises(ValidationError, match="DEFAULT_CURRENCY"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            DATABASE_URL="postgresql://localhost/finance",
            DEFAULT_CURRENCY="RUPEE",
        )

    with pytest.raises(ValidationError, match="GMAIL_CLIENT_ID"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            DATABASE_URL="postgresql://localhost/finance",
            GMAIL_CLIENT_ID="client-only",
            GMAIL_CLIENT_SECRET="",
        )

    with pytest.raises(ValidationError, match="SECRET_KEY"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            DATABASE_URL="postgresql://localhost/finance",
            APP_ENV="production",
            SECRET_KEY="dev-secret-key-change-me",
        )
