"""Application service for email/password JWT authentication and user profiles."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, UnauthorizedError
from app.core.security import create_access_token, hash_password, verify_password
from app.models.user import User
from app.repositories.user_repository import UserRepository
from app.schemas.auth import (
    AuthTokenResponse,
    UserLoginRequest,
    UserProfileResponse,
    UserProfileUpdateRequest,
    UserRegisterRequest,
)


def serialize_user_profile(user: User) -> UserProfileResponse:
    """Convert a ``User`` ORM model into a safe public profile response."""
    return UserProfileResponse(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        default_currency=user.default_currency,
        timezone=user.timezone,
        is_active=user.is_active,
        has_password=bool(user.password_hash),
        created_at=user.created_at,
    )


class AuthService:
    """Handles user registration, password login, JWT issuance, and profile updates."""

    def __init__(self, session: AsyncSession) -> None:
        """Initialize the auth service with session-bound user repository."""
        self.session = session
        self.user_repo = UserRepository(session)

    async def register(self, payload: UserRegisterRequest) -> AuthTokenResponse:
        """Register a new user or reject duplicate emails cleanly."""
        existing = await self.user_repo.get_by_email(payload.email)
        if existing is not None:
            raise ConflictError("An account with this email already exists.")

        user = User(
            email=payload.email,
            password_hash=hash_password(payload.password),
            full_name=payload.full_name.strip() if payload.full_name else None,
            default_currency=payload.default_currency,
            timezone=payload.timezone.strip(),
            is_active=True,
        )
        await self.user_repo.add(user)
        await self.session.commit()
        await self.session.refresh(user)

        token, expires_in = create_access_token(user_id=user.id, email=user.email)
        return AuthTokenResponse(
            access_token=token,
            expires_in_seconds=expires_in,
            user=serialize_user_profile(user),
        )

    async def login(self, payload: UserLoginRequest) -> AuthTokenResponse:
        """Verify email and password and issue a signed JWT access token."""
        user = await self.user_repo.get_by_email(payload.email)
        if user is None:
            raise UnauthorizedError("Invalid email or password.")
        if not user.is_active:
            raise UnauthorizedError("User account is inactive.")
        if not user.password_hash:
            raise UnauthorizedError(
                "This account uses Google Sign-In. Please continue with Google."
            )
        if not verify_password(payload.password, user.password_hash):
            raise UnauthorizedError("Invalid email or password.")

        token, expires_in = create_access_token(user_id=user.id, email=user.email)
        return AuthTokenResponse(
            access_token=token,
            expires_in_seconds=expires_in,
            user=serialize_user_profile(user),
        )

    def get_profile(self, user: User) -> UserProfileResponse:
        """Return serialized profile details for ``user``."""
        return serialize_user_profile(user)

    async def update_profile(
        self,
        user: User,
        payload: UserProfileUpdateRequest,
    ) -> UserProfileResponse:
        """Update mutable user preferences (full_name, currency, timezone)."""
        updates = payload.model_dump(exclude_unset=True)
        if "full_name" in updates:
            val = updates["full_name"]
            user.full_name = val.strip() if isinstance(val, str) and val.strip() else None
        if "default_currency" in updates and updates["default_currency"] is not None:
            user.default_currency = str(updates["default_currency"])
        if "timezone" in updates and updates["timezone"] is not None:
            user.timezone = str(updates["timezone"]).strip()

        await self.user_repo.flush()
        await self.session.commit()
        await self.session.refresh(user)
        return serialize_user_profile(user)
