"""Shared FastAPI dependencies for database sessions, JWT auth, and user resolution."""

import uuid
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import UnauthorizedError
from app.core.security import verify_access_token
from app.db.session import get_db_session
from app.models.user import User
from app.repositories.user_repository import UserRepository

DbSession = Annotated[AsyncSession, Depends(get_db_session)]


def _extract_token(request: Request) -> str | None:
    """Read JWT token from Authorization Bearer header or HttpOnly cookie."""
    auth_header = request.headers.get("Authorization")
    if auth_header:
        scheme, _, token = auth_header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise UnauthorizedError("Invalid Authorization header format.")
        return token.strip()
    cookie_token = request.cookies.get("finsight_access_token")
    if cookie_token and cookie_token.strip():
        return cookie_token.strip()
    return None


async def _resolve_user_from_token(session: AsyncSession, token: str) -> User:
    """Validate JWT token and load its active User record."""
    try:
        payload = verify_access_token(token)
        user_id = uuid.UUID(str(payload["sub"]))
    except (ValueError, KeyError) as exc:
        raise UnauthorizedError("Invalid or expired access token.") from exc

    repo = UserRepository(session)
    user = await repo.get_by_id(user_id)
    if user is None or not user.is_active:
        raise UnauthorizedError("Authenticated user not found or inactive.")
    return user


async def get_jwt_user(request: Request, session: DbSession) -> User:
    """Require a valid JWT access token."""
    token = _extract_token(request)
    if token is None:
        raise UnauthorizedError("Authentication token is required.")
    return await _resolve_user_from_token(session, token)


async def get_current_user(request: Request, session: DbSession) -> User:
    """Resolve the active FinSight user from a JWT Bearer token."""
    token = _extract_token(request)
    if token is None:
        raise UnauthorizedError("Authentication credentials were not provided.")
    return await _resolve_user_from_token(session, token)


JwtUser = Annotated[User, Depends(get_jwt_user)]
CurrentUser = Annotated[User, Depends(get_current_user)]
