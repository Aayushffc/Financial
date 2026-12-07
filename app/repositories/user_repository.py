"""Repository for User persistence operations."""

from sqlalchemy import select

from app.models.user import User
from app.repositories.base import BaseRepository


class UserRepository(BaseRepository[User]):
    """Data-access methods for ``users``."""

    model = User

    async def get_by_email(self, email: str) -> User | None:
        """Look up a user by normalized lowercase email."""
        normalized = email.strip().lower()
        stmt = select(User).where(User.email == normalized)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_or_create_dev_user(
        self,
        *,
        email: str,
        full_name: str | None = None,
        default_currency: str = "INR",
        timezone: str = "Asia/Kolkata",
    ) -> tuple[User, bool]:
        """Return the development user, creating it if it does not yet exist."""
        normalized = email.strip().lower()
        existing = await self.get_by_email(normalized)
        if existing is not None:
            return existing, False

        user = User(
            email=normalized,
            full_name=full_name,
            default_currency=default_currency,
            timezone=timezone,
        )
        await self.add(user)
        return user, True
