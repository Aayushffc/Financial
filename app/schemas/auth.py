"""Pydantic schemas for JWT authentication, registration, Google login, and profile settings."""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.account import _normalize_currency


class UserRegisterRequest(BaseModel):
    """Register a new FinSight user with email and password."""

    email: str = Field(min_length=5, max_length=320)
    password: str = Field(min_length=8, max_length=128)
    full_name: str | None = Field(default=None, max_length=150)
    default_currency: str = Field(default="INR", min_length=3, max_length=3)
    timezone: str = Field(default="Asia/Kolkata", min_length=2, max_length=64)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        """Lowercase and validate basic email formatting."""
        cleaned = value.strip().lower()
        if "@" not in cleaned or "." not in cleaned.split("@", 1)[1]:
            raise ValueError("A valid email address is required.")
        return cleaned

    @field_validator("default_currency")
    @classmethod
    def validate_currency(cls, value: str) -> str:
        """Normalize ISO currency code."""
        return _normalize_currency(value)


class UserLoginRequest(BaseModel):
    """Authenticate an existing FinSight user with email and password."""

    email: str = Field(min_length=5, max_length=320)
    password: str = Field(min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        """Lowercase email."""
        return value.strip().lower()


class UserProfileResponse(BaseModel):
    """Serialized authenticated FinSight user profile."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    full_name: str | None = None
    default_currency: str
    timezone: str
    is_active: bool
    has_password: bool = False
    created_at: datetime


class UserProfileUpdateRequest(BaseModel):
    """Update mutable profile preferences on the authenticated user."""

    full_name: str | None = Field(default=None, max_length=150)
    default_currency: str | None = Field(default=None, min_length=3, max_length=3)
    timezone: str | None = Field(default=None, min_length=2, max_length=64)

    @field_validator("default_currency")
    @classmethod
    def validate_currency(cls, value: str | None) -> str | None:
        """Normalize optional ISO currency code."""
        return _normalize_currency(value) if value is not None else None


class AuthTokenResponse(BaseModel):
    """JWT authentication response returned after register, login, or Google Sign-In."""

    access_token: str
    token_type: str = "bearer"
    expires_in_seconds: int
    user: UserProfileResponse
    connection_id: uuid.UUID | None = None


class LogoutResponse(BaseModel):
    """Stateless JWT logout confirmation."""

    logged_out: bool = True
    message: str = "Session cleared."
