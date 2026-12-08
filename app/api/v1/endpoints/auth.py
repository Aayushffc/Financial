"""API endpoints for JWT registration, login, Google Sign-In, and profile settings."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import RedirectResponse

from app.api.dependencies import DbSession, JwtUser
from app.schemas.auth import (
    AuthTokenResponse,
    LogoutResponse,
    UserLoginRequest,
    UserProfileResponse,
    UserProfileUpdateRequest,
    UserRegisterRequest,
)
from app.schemas.integration import GmailConnectResponse
from app.services.auth_service import AuthService
from app.services.integration_service import IntegrationService

router = APIRouter()


def get_auth_service(session: DbSession) -> AuthService:
    """Provide an AuthService bound to the active request DB session."""
    return AuthService(session)


def get_integration_service_for_auth(session: DbSession) -> IntegrationService:
    """Provide an IntegrationService for unified Google Sign-In OAuth flows."""
    return IntegrationService(session)


AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]
AuthIntegrationServiceDep = Annotated[
    IntegrationService,
    Depends(get_integration_service_for_auth),
]


@router.post(
    "/register",
    response_model=AuthTokenResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a FinSight user account and return a JWT",
)
async def register_user(
    payload: UserRegisterRequest,
    service: AuthServiceDep,
) -> AuthTokenResponse:
    """Create a new user with scrypt-hashed password and return a signed access token."""
    return await service.register(payload)


@router.post(
    "/login",
    response_model=AuthTokenResponse,
    summary="Authenticate user credentials and return a JWT",
)
async def login_user(
    payload: UserLoginRequest,
    service: AuthServiceDep,
) -> AuthTokenResponse:
    """Verify email/password credentials and return a signed JWT access token."""
    return await service.login(payload)


@router.get(
    "/google/start",
    response_model=GmailConnectResponse,
    responses={307: {"description": "Redirect to Google OAuth consent screen"}},
    summary="Initiate unified Sign In with Google (mints JWT + connects Gmail)",
)
async def start_google_login(
    service: AuthIntegrationServiceDep,
    login_hint: str | None = Query(default=None),
    redirect: bool = Query(default=False),
    next_url: str | None = Query(default=None),
) -> GmailConnectResponse | RedirectResponse:
    """Generate a Google OAuth consent URL for authentication and Gmail connection."""
    result = service.start_google_login(login_hint=login_hint, next_url=next_url)
    if redirect:
        return RedirectResponse(url=result.authorization_url)
    return result


@router.get(
    "/me",
    response_model=UserProfileResponse,
    summary="Get authenticated user profile (requires Bearer JWT)",
)
async def get_authenticated_profile(
    jwt_user: JwtUser,
    service: AuthServiceDep,
) -> UserProfileResponse:
    """Return profile details for the JWT-authenticated FinSight user."""
    return service.get_profile(jwt_user)


@router.patch(
    "/me",
    response_model=UserProfileResponse,
    summary="Update authenticated user profile preferences",
)
async def update_authenticated_profile(
    payload: UserProfileUpdateRequest,
    jwt_user: JwtUser,
    service: AuthServiceDep,
) -> UserProfileResponse:
    """Update full name, default currency, or timezone on the authenticated user."""
    return await service.update_profile(jwt_user, payload)


@router.post(
    "/logout",
    response_model=LogoutResponse,
    summary="Acknowledge client logout",
)
async def logout_user() -> LogoutResponse:
    """Confirm stateless JWT logout so client removes stored token."""
    return LogoutResponse()
