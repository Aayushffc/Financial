"""Application configuration loaded from environment variables and `.env`."""

import re
from functools import lru_cache
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_ALLOWED_ENVS = frozenset({"development", "test", "staging", "production"})
_ALLOWED_LOG_LEVELS = frozenset({"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"})
_ISO_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_IANA_TZ_RE = re.compile(
    r"^(?:UTC|GMT|(?:Africa|America|Antarctica|Arctic|Asia|Atlantic|Australia|"
    r"Europe|Indian|Pacific|Etc)/[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)?)$"
)
_WEAK_SECRET_KEYS = frozenset({"change-me-in-production", "dev-secret-key-change-me"})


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
    PORT: int = Field(default=8000, ge=1, le=65535)
    FRONTEND_URL: str = "http://127.0.0.1:3000"
    CORS_ORIGINS: list[str] = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]
    LOG_LEVEL: str = "INFO"
    SECRET_KEY: str = "change-me-in-production"
    TOKEN_ENCRYPTION_KEY: str | None = None
    JWT_EXPIRE_MINUTES: int = Field(default=10080, ge=1)
    ALLOW_DEV_USER_FALLBACK: bool = True

    # Development / MCP fallback user
    DEV_USER_EMAIL: str = "dev@finsight.local"
    DEV_USER_NAME: str = "Dev User"

    # Database
    DATABASE_URL: str
    DB_ECHO: bool = False
    DB_POOL_SIZE: int = Field(default=5, ge=1, le=100)
    DB_MAX_OVERFLOW: int = Field(default=10, ge=0, le=100)
    DB_POOL_RECYCLE: int = Field(default=300, ge=0)

    # Gmail / Email Ingestion
    GMAIL_CLIENT_ID: str | None = None
    GMAIL_CLIENT_SECRET: str | None = None
    GMAIL_REDIRECT_URI: str = "http://127.0.0.1:8000/api/v1/integrations/gmail/callback"
    GMAIL_SCOPES: str = "https://www.googleapis.com/auth/gmail.readonly"
    GMAIL_INITIAL_SYNC_LOOKBACK_DAYS: int = Field(default=365, ge=1, le=3650)
    RAW_RECORD_RETENTION_DAYS: int = Field(default=365, ge=1, le=3650)
    GMAIL_FINANCIAL_QUERY_GROUPS: list[str] = [
        "{debited credited transaction UPI}",
        "{statement bill payment due}",
        "{salary credited refund received}",
        "{purchase order invoice receipt}",
    ]

    # AI Agent (Groq) & Vector Embeddings (Gemini)
    LLM_MODEL: str = "openai/gpt-oss-120b"
    GROQ_API_KEY: str | None = None
    EMBEDDING_MODEL: str = "gemini-embedding-001"
    EMBEDDING_DIMENSIONS: int = Field(default=1536, ge=1, le=4096)
    GEMINI_API_KEY: str | None = None

    # AI Security, Rate Limits & Execution Budgets
    AI_RATE_LIMIT_REQUESTS: int = Field(default=30, ge=1)
    AI_RATE_LIMIT_WINDOW_SECONDS: int = Field(default=60, ge=1)
    AI_MAX_TOOL_CALLS_PER_RUN: int = Field(default=12, ge=1, le=50)
    AI_REQUEST_TIMEOUT_SECONDS: float = Field(default=45.0, gt=0.0)

    # Locale Defaults
    DEFAULT_TIMEZONE: str = "Asia/Kolkata"
    DEFAULT_CURRENCY: str = "INR"

    @field_validator(
        "TOKEN_ENCRYPTION_KEY",
        "GMAIL_CLIENT_ID",
        "GMAIL_CLIENT_SECRET",
        "GROQ_API_KEY",
        "GEMINI_API_KEY",
        mode="before",
    )
    @classmethod
    def _empty_str_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("DATABASE_URL")
    @classmethod
    def _validate_database_url(cls, value: str) -> str:
        cleaned = value.strip()
        scheme = urlsplit(cleaned).scheme.lower()
        if scheme not in {"postgres", "postgresql", "postgresql+asyncpg"}:
            raise ValueError(
                "DATABASE_URL must use a postgres://, postgresql://, "
                "or postgresql+asyncpg:// scheme"
            )
        return cleaned

    @field_validator("APP_ENV")
    @classmethod
    def _validate_app_env(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in _ALLOWED_ENVS:
            allowed = ", ".join(sorted(_ALLOWED_ENVS))
            raise ValueError(f"APP_ENV must be one of: {allowed}")
        return normalized

    @field_validator("LOG_LEVEL")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        normalized = value.strip().upper()
        if normalized not in _ALLOWED_LOG_LEVELS:
            allowed = ", ".join(sorted(_ALLOWED_LOG_LEVELS))
            raise ValueError(f"LOG_LEVEL must be one of: {allowed}")
        return normalized

    @field_validator("DEFAULT_CURRENCY")
    @classmethod
    def _validate_currency(cls, value: str) -> str:
        normalized = value.strip().upper()
        if not _ISO_CURRENCY_RE.match(normalized):
            raise ValueError("DEFAULT_CURRENCY must be a 3-letter ISO-4217 code (e.g., INR)")
        return normalized

    @field_validator("DEFAULT_TIMEZONE")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        cleaned = value.strip()
        if not _IANA_TZ_RE.match(cleaned):
            raise ValueError(f"Invalid IANA timezone: {cleaned}")
        if available_timezones():
            try:
                ZoneInfo(cleaned)
            except ZoneInfoNotFoundError as exc:
                raise ValueError(f"Invalid IANA timezone: {cleaned}") from exc
        return cleaned

    @model_validator(mode="after")
    def _validate_cross_field_rules(self) -> "Settings":
        if bool(self.GMAIL_CLIENT_ID) != bool(self.GMAIL_CLIENT_SECRET):
            raise ValueError("GMAIL_CLIENT_ID and GMAIL_CLIENT_SECRET must be set together")
        if self.APP_ENV == "production" and (
            self.SECRET_KEY in _WEAK_SECRET_KEYS or len(self.SECRET_KEY.strip()) < 16
        ):
            raise ValueError(
                "SECRET_KEY must be at least 16 characters and not a default "
                "placeholder in production"
            )
        return self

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
