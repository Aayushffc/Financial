"""Application configuration loaded from environment variables and `.env`."""

from functools import lru_cache
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def normalize_asyncpg_url(url: str) -> str:
    """Normalize a PostgreSQL connection URL for SQLAlchemy + asyncpg.

    - Converts ``postgres://`` or ``postgresql://`` schemes to ``postgresql+asyncpg://``.
    - Translates libpq ``sslmode`` into asyncpg's ``ssl`` query parameter.
    - Strips libpq-only parameters (such as ``channel_binding``) unsupported by asyncpg.
    """
    parsed = urlsplit(url)
    scheme = parsed.scheme
    if scheme in {"postgres", "postgresql"}:
        scheme = "postgresql+asyncpg"

    query_params: list[tuple[str, str]] = []
    has_ssl = any(k == "ssl" for k, _ in parse_qsl(parsed.query, keep_blank_values=True))

    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        if key == "channel_binding":
            continue
        if key == "sslmode":
            if not has_ssl:
                query_params.append(("ssl", value))
                has_ssl = True
            continue
        query_params.append((key, value))

    return urlunsplit(
        (
            scheme,
            parsed.netloc,
            parsed.path,
            urlencode(query_params),
            parsed.fragment,
        )
    )


class Settings(BaseSettings):
    """Typed application settings sourced from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application
    APP_NAME: str = "Financial Tracker API"
    APP_VERSION: str = "0.1.0"
    APP_ENV: str = "development"
    DEBUG: bool = False
    API_V1_PREFIX: str = "/api/v1"
    HOST: str = "127.0.0.1"
    PORT: int = 8000
    FRONTEND_URL: str = "http://127.0.0.1:3000"
    CORS_ORIGINS: list[str] = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]
    LOG_LEVEL: str = "INFO"
    SECRET_KEY: str = "change-me-in-production"
    TOKEN_ENCRYPTION_KEY: str | None = None
    JWT_EXPIRE_MINUTES: int = 10080
    ALLOW_DEV_USER_FALLBACK: bool = True

    # Development Default User (until full auth is wired)
    DEV_USER_EMAIL: str = "dev@finsight.local"
    DEV_USER_NAME: str = "Dev User"

    # Database
    DATABASE_URL: str
    DB_ECHO: bool = False
    DB_POOL_SIZE: int = 5
    DB_MAX_OVERFLOW: int = 10
    DB_POOL_RECYCLE: int = 300

    # Gmail / Email Ingestion
    GMAIL_CLIENT_ID: str | None = None
    GMAIL_CLIENT_SECRET: str | None = None
    GMAIL_REDIRECT_URI: str = "http://127.0.0.1:8000/api/v1/integrations/gmail/callback"
    GMAIL_SCOPES: str = "https://www.googleapis.com/auth/gmail.readonly"
    GMAIL_INITIAL_SYNC_LOOKBACK_DAYS: int = 365
    RAW_RECORD_RETENTION_DAYS: int = 365
    GMAIL_FINANCIAL_QUERY_GROUPS: list[str] = [
        "{debited credited transaction UPI}",
        "{statement bill payment due}",
        "{salary credited refund received}",
        "{purchase order invoice receipt}",
    ]

    # AI Agent / LLM Providers
    LLM_PROVIDER: str = "groq"
    LLM_MODEL: str = "openai/gpt-oss-120b"
    GROQ_API_KEY: str | None = None
    OPENAI_API_KEY: str | None = None
    ANTHROPIC_API_KEY: str | None = None

    # Vector Embeddings (Gemini only)
    EMBEDDING_PROVIDER: str = "gemini"
    EMBEDDING_MODEL: str = "gemini-embedding-001"
    EMBEDDING_DIMENSIONS: int = 1536
    GEMINI_API_KEY: str | None = None

    # AI Security, Rate Limits & Execution Budgets
    AI_RATE_LIMIT_REQUESTS: int = 30
    AI_RATE_LIMIT_WINDOW_SECONDS: int = 60
    AI_MAX_TOOL_CALLS_PER_RUN: int = 12
    AI_REQUEST_TIMEOUT_SECONDS: float = 45.0

    # Locale Defaults
    DEFAULT_TIMEZONE: str = "Asia/Kolkata"
    DEFAULT_CURRENCY: str = "INR"

    @field_validator(
        "TOKEN_ENCRYPTION_KEY",
        "GMAIL_CLIENT_ID",
        "GMAIL_CLIENT_SECRET",
        "GROQ_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        mode="before",
    )
    @classmethod
    def _empty_str_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @property
    def async_database_url(self) -> str:
        """Return the normalized ``postgresql+asyncpg://`` URL."""
        return normalize_asyncpg_url(self.DATABASE_URL)


def load_settings() -> Settings:
    """Load and return a fresh Settings instance from `.env` and environment."""
    return Settings()  # type: ignore[call-arg]


@lru_cache
def get_settings() -> Settings:
    """Return the cached application settings instance."""
    return load_settings()


settings = get_settings()
