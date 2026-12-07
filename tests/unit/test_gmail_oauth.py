"""Unit tests for GoogleOAuthClient and GmailClient using HTTPX MockTransport."""

from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.core.exceptions import ExternalServiceError, UnauthorizedError
from app.infra.gmail import (
    GmailClient,
    GoogleOAuthClient,
    OAuthConfigurationError,
    OAuthRevokedError,
)


@pytest.mark.unit
def test_build_authorization_url_requires_credentials() -> None:
    """Raise OAuthConfigurationError when Google client credentials are missing."""
    client = GoogleOAuthClient(client_id="", client_secret="")
    with pytest.raises(OAuthConfigurationError):
        client.build_authorization_url(state="state-123")


@pytest.mark.unit
def test_build_authorization_url_includes_offline_params() -> None:
    """Verify generated Google OAuth URL includes offline access and state params."""
    client = GoogleOAuthClient(
        client_id="client-id-1",
        client_secret="secret-1",
        redirect_uri="http://127.0.0.1:8000/api/v1/integrations/gmail/callback",
        scopes=["https://www.googleapis.com/auth/gmail.readonly"],
    )
    url = client.build_authorization_url(state="csrf-state", login_hint="me@gmail.com")
    parsed = urlsplit(url)
    params = parse_qs(parsed.query)

    assert parsed.netloc == "accounts.google.com"
    assert params["client_id"] == ["client-id-1"]
    assert params["state"] == ["csrf-state"]
    assert params["access_type"] == ["offline"]
    assert params["prompt"] == ["consent"]
    assert params["login_hint"] == ["me@gmail.com"]


@pytest.mark.unit
async def test_exchange_code_and_refresh_error_handling() -> None:
    """Verify code exchange success and invalid_grant mapping to OAuthRevokedError."""

    def handler(request: httpx.Request) -> httpx.Response:
        body_text = request.content.decode("utf-8")
        if "grant_type=authorization_code" in body_text:
            return httpx.Response(
                200,
                json={
                    "access_token": "ya29.access",
                    "refresh_token": "1//refresh",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                    "scope": "https://www.googleapis.com/auth/gmail.readonly",
                },
            )
        if "grant_type=refresh_token" in body_text:
            return httpx.Response(
                400,
                json={"error": "invalid_grant", "error_description": "Token has been revoked."},
            )
        if "revoke" in str(request.url):
            return httpx.Response(200)
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
        oauth = GoogleOAuthClient(
            client_id="cid",
            client_secret="csec",
            http_client=mock_http,
        )
        tokens = await oauth.exchange_code("auth-code-1")
        assert tokens.access_token == "ya29.access"
        assert tokens.refresh_token == "1//refresh"
        assert tokens.expires_in == 3600

        with pytest.raises(OAuthRevokedError):
            await oauth.refresh_access_token("1//refresh")

        assert await oauth.revoke_token("1//refresh") is True


@pytest.mark.unit
async def test_gmail_client_profile_and_errors() -> None:
    """Verify Gmail profile parsing and HTTP error translation."""

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization")
        if auth == "Bearer valid-token":
            return httpx.Response(
                200,
                json={
                    "emailAddress": "User@Gmail.com",
                    "messagesTotal": 420,
                    "threadsTotal": 210,
                    "historyId": "98765",
                },
            )
        if auth == "Bearer expired-token":
            return httpx.Response(401, json={"error": {"message": "Invalid Credentials"}})
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
        gmail = GmailClient(http_client=mock_http)
        profile = await gmail.get_profile("valid-token")
        assert profile.email_address == "user@gmail.com"
        assert profile.messages_total == 420
        assert profile.history_id == "98765"

        with pytest.raises(UnauthorizedError):
            await gmail.get_profile("expired-token")

        with pytest.raises(ExternalServiceError):
            await gmail.get_profile("server-error-token")
