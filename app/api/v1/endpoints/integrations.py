"""API endpoints for managing external financial connections (Gmail OAuth)."""

import uuid
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query
from fastapi.responses import RedirectResponse

from app.api.dependencies import CurrentUser, DbSession
from app.core.exceptions import AppError
from app.models.financial_connection import ConnectionProvider
from app.schemas.auth import AuthTokenResponse
from app.schemas.integration import (
    ConnectionListResponse,
    DisconnectResponse,
    FinancialConnectionResponse,
    GmailConnectResponse,
    GmailProfileVerifyResponse,
)
from app.services.integration_service import IntegrationService

router = APIRouter()


def get_integration_service(session: DbSession) -> IntegrationService:
    """Provide an IntegrationService bound to the active request DB session."""
    return IntegrationService(session)


IntegrationServiceDep = Annotated[IntegrationService, Depends(get_integration_service)]


@router.get("", response_model=ConnectionListResponse, summary="List connected integrations")
async def list_connections(
    current_user: CurrentUser,
    service: IntegrationServiceDep,
    provider: ConnectionProvider | None = None,
) -> ConnectionListResponse:
    """List all external financial connections owned by the active user."""
    connections = await service.list_connections(current_user, provider=provider)
    items = [FinancialConnectionResponse.from_orm_connection(conn) for conn in connections]
    return ConnectionListResponse(items=items, total=len(items))


@router.get(
    "/gmail/connect",
    response_model=GmailConnectResponse,
    responses={307: {"description": "Redirect to Google OAuth consent screen"}},
    summary="Initiate Gmail Google OAuth flow",
)
async def connect_gmail(
    current_user: CurrentUser,
    service: IntegrationServiceDep,
    login_hint: str | None = Query(default=None, description="Optional Gmail hint"),
    redirect: bool = Query(
        default=False,
        description="Redirect directly to Google consent screen instead of returning JSON",
    ),
    next_url: str | None = Query(
        default=None,
        description="Optional frontend URL to redirect back to after OAuth callback",
    ),
) -> GmailConnectResponse | RedirectResponse:
    """Generate a Google OAuth URL (or redirect directly) to connect a Gmail account."""
    result = service.start_gmail_connect(
        current_user,
        login_hint=login_hint,
        next_url=next_url,
    )
    if redirect:
        return RedirectResponse(url=result.authorization_url)
    return result


@router.get(
    "/gmail/callback",
    response_model=None,
    responses={307: {"description": "Redirect back to frontend after OAuth callback"}},
    summary="Handle Google OAuth callback",
)
async def gmail_callback(
    service: IntegrationServiceDep,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> FinancialConnectionResponse | AuthTokenResponse | RedirectResponse:
    """Exchange Google authorization code for encrypted tokens (and JWT on google_login)."""
    try:
        connection, next_url, auth_token = await service.handle_oauth_callback(
            code=code,
            state=state,
            error=error,
        )
    except AppError as exc:
        fallback_next = service.extract_next_url(state)
        if fallback_next:
            sep = "&" if "?" in fallback_next else "?"
            params = urlencode({"gmail_error": exc.message})
            return RedirectResponse(url=f"{fallback_next}{sep}{params}")
        raise

    if auth_token is not None:
        if next_url:
            frag = urlencode(
                {
                    "token": auth_token.access_token,
                    "email": auth_token.user.email,
                    "connection_id": str(connection.id),
                    "gmail_connected": "1",
                }
            )
            return RedirectResponse(url=f"{next_url}#{frag}")
        return auth_token

    if next_url:
        sep = "&" if "?" in next_url else "?"
        params = urlencode(
            {
                "gmail_connected": "1",
                "connection_id": str(connection.id),
                "email": connection.account_email or "",
            }
        )
        return RedirectResponse(url=f"{next_url}{sep}{params}")

    return FinancialConnectionResponse.from_orm_connection(connection)


@router.get(
    "/{connection_id}",
    response_model=FinancialConnectionResponse,
    summary="Get connection status",
)
async def get_connection(
    connection_id: uuid.UUID,
    current_user: CurrentUser,
    service: IntegrationServiceDep,
) -> FinancialConnectionResponse:
    """Retrieve status and sync metadata for a single connected account."""
    connection = await service.get_connection(current_user, connection_id)
    return FinancialConnectionResponse.from_orm_connection(connection)


@router.post(
    "/{connection_id}/verify",
    response_model=GmailProfileVerifyResponse,
    summary="Verify Gmail connection and refresh token if needed",
)
async def verify_gmail_connection(
    connection_id: uuid.UUID,
    current_user: CurrentUser,
    service: IntegrationServiceDep,
) -> GmailProfileVerifyResponse:
    """Fetch live Gmail profile metadata, automatically refreshing expired tokens."""
    connection, profile, refreshed = await service.verify_gmail_connection(
        current_user,
        connection_id,
    )
    return GmailProfileVerifyResponse(
        connection_id=connection.id,
        account_email=profile.email_address,
        messages_total=profile.messages_total,
        threads_total=profile.threads_total,
        history_id=profile.history_id,
        token_refreshed=refreshed,
    )


@router.delete(
    "/{connection_id}",
    response_model=DisconnectResponse,
    summary="Disconnect and revoke integration",
)
async def disconnect_connection(
    connection_id: uuid.UUID,
    current_user: CurrentUser,
    service: IntegrationServiceDep,
) -> DisconnectResponse:
    """Revoke OAuth tokens and remove stored credentials for a connection."""
    connection, remote_revoked = await service.disconnect_connection(current_user, connection_id)
    return DisconnectResponse(
        connection_id=connection.id,
        status=connection.status,
        remote_revoked=remote_revoked,
        message="Integration disconnected and credentials removed.",
    )
