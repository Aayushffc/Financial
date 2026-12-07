"""Google OAuth 2.0 client for Gmail authorization, token exchange, refresh, and revocation."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx

from app.core.config import settings
from app.core.exceptions import AppError, ExternalServiceError, UnauthorizedError

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"


class OAuthConfigurationError(AppError):
    """Raised when required Google OAuth client credentials are missing."""

    status_code = 503
    error_code = "gmail_oauth_not_configured"


class OAuthRevokedError(UnauthorizedError):
    """Raised when Google rejects a refresh token as expired or revoked."""

    error_code = "oauth_token_revoked"


@dataclass(frozen=True, slots=True)
class OAuthTokens:
    """Normalized token response returned by Google OAuth token endpoint."""

    access_token: str
    refresh_token: str | None = None
    expires_in: int | None = None
    token_type: str = "Bearer"
    scope: str | None = None

    def compute_expires_at(self, *, now: datetime | None = None) -> datetime | None:
        """Compute UTC expiration timestamp from ``expires_in`` seconds."""
        if self.expires_in is None:
            return None
        base = now or datetime.now(UTC)
        return base + timedelta(seconds=self.expires_in)


class GoogleOAuthClient:
    """Async client for Google's OAuth 2.0 endpoints."""

    def __init__(
        self,
        *,
        client_id: str | None = None,
        client_secret: str | None = None,
        redirect_uri: str | None = None,
        scopes: list[str] | None = None,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self.client_id = client_id if client_id is not None else settings.GMAIL_CLIENT_ID
        self.client_secret = (
            client_secret if client_secret is not None else settings.GMAIL_CLIENT_SECRET
        )
        self.redirect_uri = redirect_uri or settings.GMAIL_REDIRECT_URI
        self.scopes = scopes if scopes is not None else settings.GMAIL_SCOPES.split()
        self._http_client = http_client
        self._timeout_seconds = timeout_seconds

    def _require_credentials(self) -> tuple[str, str]:
        if not self.client_id or not self.client_secret:
            raise OAuthConfigurationError(
                "Google OAuth is not configured. Set GMAIL_CLIENT_ID and GMAIL_CLIENT_SECRET."
            )
        return self.client_id, self.client_secret

    @asynccontextmanager
    async def _client(self) -> AsyncGenerator[httpx.AsyncClient]:
        if self._http_client is not None:
            yield self._http_client
            return
        async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
            yield client

    def build_authorization_url(self, *, state: str, login_hint: str | None = None) -> str:
        """Build the Google OAuth consent screen URL with offline access."""
        client_id, _ = self._require_credentials()
        params: dict[str, str] = {
            "client_id": client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": " ".join(self.scopes),
            "state": state,
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
        }
        if login_hint:
            params["login_hint"] = login_hint
        return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"

    async def exchange_code(self, code: str) -> OAuthTokens:
        """Exchange an authorization code for access and refresh tokens."""
        client_id, client_secret = self._require_credentials()
        payload = {
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": self.redirect_uri,
            "grant_type": "authorization_code",
        }
        return await self._post_token_request(payload, context="code exchange")

    async def refresh_access_token(self, refresh_token: str) -> OAuthTokens:
        """Obtain a fresh access token using an existing refresh token."""
        client_id, client_secret = self._require_credentials()
        payload = {
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "refresh_token",
        }
        return await self._post_token_request(payload, context="token refresh")

    async def revoke_token(self, token: str) -> bool:
        """Attempt to revoke an access or refresh token with Google."""
        try:
            async with self._client() as client:
                response = await client.post(
                    GOOGLE_REVOKE_URL,
                    data={"token": token},
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
        except httpx.HTTPError:
            return False
        return response.status_code == 200

    async def _post_token_request(self, data: dict[str, str], *, context: str) -> OAuthTokens:
        try:
            async with self._client() as client:
                response = await client.post(
                    GOOGLE_TOKEN_URL,
                    data=data,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
        except httpx.HTTPError as exc:
            raise ExternalServiceError(
                f"Failed to reach Google OAuth during {context}.",
                details={"reason": str(exc)},
            ) from exc

        body = _safe_json(response)
        if response.status_code >= 400:
            error_code = body.get("error")
            error_desc = body.get("error_description") or error_code or response.text
            if error_code == "invalid_grant":
                raise OAuthRevokedError(
                    "Google OAuth grant is invalid, expired, or revoked.",
                    details={"google_error": error_desc},
                )
            raise ExternalServiceError(
                f"Google OAuth {context} failed.",
                details={"status_code": response.status_code, "error": error_desc},
            )

        access_token = body.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise ExternalServiceError(f"Google OAuth {context} response missing access_token.")

        refresh_token = body.get("refresh_token")
        expires_in = body.get("expires_in")
        return OAuthTokens(
            access_token=access_token,
            refresh_token=refresh_token if isinstance(refresh_token, str) else None,
            expires_in=int(expires_in) if isinstance(expires_in, int | float) else None,
            token_type=str(body.get("token_type") or "Bearer"),
            scope=body.get("scope") if isinstance(body.get("scope"), str) else None,
        )


def _safe_json(response: httpx.Response) -> dict[str, Any]:
    try:
        parsed = response.json()
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}
