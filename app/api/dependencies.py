"""Shared FastAPI dependencies for database sessions and current user resolution."""

from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import UnauthorizedError
from app.db.session import get_db_session
from app.models.user import User
from app.repositories.user_repository import UserRepository

DbSession = Annotated[AsyncSession, Depends(get_db_session)]


async def get_current_user(session: DbSession) -> User:
    """Resolve the active FinSight user.

    Currently returns (and auto-seeds on first use) the configured development user
    so multi-user ownership works cleanly before login authentication is added.
    """
    repo = UserRepository(session)
    user, created = await repo.get_or_create_dev_user(
        email=settings.DEV_USER_EMAIL,
        full_name=settings.DEV_USER_NAME,
        default_currency=settings.DEFAULT_CURRENCY,
        timezone=settings.DEFAULT_TIMEZONE,
    )
    if created:
        await session.commit()
        await session.refresh(user)

    if not user.is_active:
        raise UnauthorizedError("User account is inactive.")

    return user


CurrentUser = Annotated[User, Depends(get_current_user)]
