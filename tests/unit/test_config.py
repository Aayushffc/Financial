"""Unit tests for configuration and database URL normalization."""

import pytest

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
    """Ensure blank or whitespace-only optional API keys normalize to None."""
    cfg = Settings(
        DATABASE_URL="postgresql://user:pass@localhost:5432/finance",
        OPENAI_API_KEY="   ",
        ANTHROPIC_API_KEY="",
        GROQ_API_KEY=" gsk_test_123 ",
        GEMINI_API_KEY=" gem_test_456 ",
    )
    assert cfg.OPENAI_API_KEY is None
    assert cfg.ANTHROPIC_API_KEY is None
    assert cfg.GROQ_API_KEY == "gsk_test_123"
    assert cfg.GEMINI_API_KEY == "gem_test_456"
    assert cfg.EMBEDDING_MODEL == "gemini-embedding-001"
