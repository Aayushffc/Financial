"""API lifecycle tests for Gmail Google OAuth integration endpoints."""

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from app.api.dependencies import get_current_user
from app.api.v1.endpoints.integrations import get_integration_service
from app.infra.gmail import GmailClient, GoogleOAuthClient
from app.main import app
from app.models.financial_connection import (
    ConnectionProvider,
    ConnectionStatus,
    FinancialConnection,
)
from app.models.oauth_credential import OAuthCredential
from app.models.user import User
from app.services.integration_service import IntegrationService


class _FakeSession:
    async def commit(self) -> None:
        return None

    async def flush(self) -> None:
        return None


class _FakeUserRepo:
    def __init__(self, user: User) -> None:
        self._user = user

    async def get_by_id(self, user_id: uuid.UUID) -> User | None:
        return self._user if self._user.id == user_id else None


class _FakeConnectionRepo:
    def __init__(self) -> None:
        self.items: dict[uuid.UUID, FinancialConnection] = {}

    async def flush(self) -> None:
        return None

    async def get_by_id_for_user(
        self,
        connection_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_credential: bool = False,
    ) -> FinancialConnection | None:
        _ = include_credential
        conn = self.items.get(connection_id)
        if conn is None or conn.user_id != user_id:
            return None
        return conn

    async def get_by_user_provider_email(
        self,
        *,
        user_id: uuid.UUID,
        provider: ConnectionProvider,
        account_email: str,
    ) -> FinancialConnection | None:
        normalized = account_email.strip().lower()
        for conn in self.items.values():
            if (
                conn.user_id == user_id
                and conn.provider == provider
                and conn.account_email == normalized
            ):
                return conn
        return None

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        provider: ConnectionProvider | None = None,
    ) -> list[FinancialConnection]:
        return [
            conn
            for conn in self.items.values()
            if conn.user_id == user_id and (provider is None or conn.provider == provider)
        ]

    async def create_connection(
        self,
        *,
        user_id: uuid.UUID,
        provider: ConnectionProvider,
        account_email: str | None = None,
        external_account_id: str | None = None,
        display_name: str | None = None,
        status: ConnectionStatus = ConnectionStatus.PENDING,
        scopes: list[str] | None = None,
    ) -> FinancialConnection:
        now = datetime.now(UTC)
        conn = FinancialConnection(
            id=uuid.uuid4(),
            user_id=user_id,
            provider=provider,
            account_email=account_email.strip().lower() if account_email else None,
            external_account_id=external_account_id,
            display_name=display_name,
            status=status,
            scopes=list(scopes) if scopes else [],
            created_at=now,
            updated_at=now,
        )
        conn.oauth_credential = None
        self.items[conn.id] = conn
        return conn

    async def update_status(
        self,
        connection: FinancialConnection,
        *,
        status: ConnectionStatus,
        last_error: str | None = None,
        last_synced_at: datetime | None = None,
        sync_cursor: str | None = None,
    ) -> FinancialConnection:
        connection.status = status
        connection.last_error = last_error
        if last_synced_at is not None:
            connection.last_synced_at = last_synced_at
        if sync_cursor is not None:
            connection.sync_cursor = sync_cursor
        connection.updated_at = datetime.now(UTC)
        return connection


class _FakeCredentialRepo:
    def __init__(self, conn_repo: _FakeConnectionRepo) -> None:
        self._conn_repo = conn_repo
        self.by_connection: dict[uuid.UUID, OAuthCredential] = {}

    async def get_by_connection_id(self, connection_id: uuid.UUID) -> OAuthCredential | None:
        return self.by_connection.get(connection_id)

    async def upsert_for_connection(
        self,
        *,
        connection_id: uuid.UUID,
        encrypted_access_token: str,
        encrypted_refresh_token: str | None = None,
        token_type: str = "Bearer",
        expires_at: datetime | None = None,
        scope: str | None = None,
        last_refreshed_at: datetime | None = None,
    ) -> OAuthCredential:
        now = datetime.now(UTC)
        existing = self.by_connection.get(connection_id)
        if existing is None:
            cred = OAuthCredential(
                id=uuid.uuid4(),
                connection_id=connection_id,
                encrypted_access_token=encrypted_access_token,
                encrypted_refresh_token=encrypted_refresh_token,
                token_type=token_type,
                expires_at=expires_at,
                scope=scope,
                last_refreshed_at=last_refreshed_at,
                created_at=now,
                updated_at=now,
            )
            self.by_connection[connection_id] = cred
            self._conn_repo.items[connection_id].oauth_credential = cred
            return cred

        existing.encrypted_access_token = encrypted_access_token
        if encrypted_refresh_token is not None:
            existing.encrypted_refresh_token = encrypted_refresh_token
        existing.token_type = token_type
        existing.expires_at = expires_at
        if scope is not None:
            existing.scope = scope
        if last_refreshed_at is not None:
            existing.last_refreshed_at = last_refreshed_at
        existing.updated_at = now
        return existing

    async def delete_by_connection_id(self, connection_id: uuid.UUID) -> None:
        self.by_connection.pop(connection_id, None)
        conn = self._conn_repo.items.get(connection_id)
        if conn is not None:
            conn.oauth_credential = None


@pytest.mark.api
async def test_full_gmail_oauth_lifecycle() -> None:
    """Exercise connect -> callback -> list -> verify/refresh -> revoked -> disconnect."""
    state_flags = {
        "refresh_count": 0,
        "revoke_should_fail_next_refresh": False,
    }

    def google_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "oauth2.googleapis.com/token" in url:
            body = request.content.decode("utf-8")
            if "grant_type=authorization_code" in body:
                return httpx.Response(
                    200,
                    json={
                        "access_token": "ya29.initial-token",
                        "refresh_token": "1//initial-refresh",
                        "expires_in": 3600,
                        "token_type": "Bearer",
                        "scope": "https://www.googleapis.com/auth/gmail.readonly",
                    },
                )
            if "grant_type=refresh_token" in body:
                if state_flags["revoke_should_fail_next_refresh"]:
                    return httpx.Response(400, json={"error": "invalid_grant"})
                state_flags["refresh_count"] += 1
                return httpx.Response(
                    200,
                    json={
                        "access_token": f"ya29.refreshed-{state_flags['refresh_count']}",
                        "expires_in": 3600,
                        "token_type": "Bearer",
                    },
                )
        if "oauth2.googleapis.com/revoke" in url:
            return httpx.Response(200)
        if "gmail.googleapis.com/gmail/v1/users/me/profile" in url:
            return httpx.Response(
                200,
                json={
                    "emailAddress": "FinSightUser@gmail.com",
                    "messagesTotal": 120,
                    "threadsTotal": 80,
                    "historyId": "100200",
                },
            )
        return httpx.Response(404)

    now = datetime.now(UTC)
    test_user = User(
        id=uuid.uuid4(),
        email="oauth-test@example.com",
        full_name="OAuth Test User",
        default_currency="INR",
        timezone="Asia/Kolkata",
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    fake_session = _FakeSession()
    fake_user_repo = _FakeUserRepo(test_user)
    fake_conn_repo = _FakeConnectionRepo()
    fake_cred_repo = _FakeCredentialRepo(fake_conn_repo)

    async with httpx.AsyncClient(transport=httpx.MockTransport(google_handler)) as mock_http:
        oauth_client = GoogleOAuthClient(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="http://127.0.0.1:8000/api/v1/integrations/gmail/callback",
            http_client=mock_http,
        )
        gmail_client = GmailClient(http_client=mock_http)

        service = IntegrationService(
            fake_session,  # type: ignore[arg-type]
            oauth_client=oauth_client,
            gmail_client=gmail_client,
        )
        service.user_repo = fake_user_repo  # type: ignore[assignment]
        service.connection_repo = fake_conn_repo  # type: ignore[assignment]
        service.credential_repo = fake_cred_repo  # type: ignore[assignment]

        app.dependency_overrides[get_current_user] = lambda: test_user
        app.dependency_overrides[get_integration_service] = lambda: service

        try:
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                # 1. Start Gmail connect
                connect_res = await client.get("/api/v1/integrations/gmail/connect")
                assert connect_res.status_code == 200
                connect_data = connect_res.json()
                assert "accounts.google.com" in connect_data["authorization_url"]
                state_token = connect_data["state"]

                # 2. Denied callback returns 400
                denied_res = await client.get(
                    "/api/v1/integrations/gmail/callback",
                    params={"error": "access_denied"},
                )
                assert denied_res.status_code == 400

                # 3. Tampered state returns 400
                bad_state_res = await client.get(
                    "/api/v1/integrations/gmail/callback",
                    params={"code": "abc", "state": "invalid.state"},
                )
                assert bad_state_res.status_code == 400

                # 4. Valid OAuth callback persists connection + encrypted credentials
                cb_res = await client.get(
                    "/api/v1/integrations/gmail/callback",
                    params={"code": "google-code-1", "state": state_token},
                )
                assert cb_res.status_code == 200
                conn_data = cb_res.json()
                conn_id = conn_data["id"]
                assert conn_data["account_email"] == "finsightuser@gmail.com"
                assert conn_data["status"] == ConnectionStatus.ACTIVE.value
                assert conn_data["has_refresh_token"] is True
                assert "encrypted_access_token" not in conn_data

                # 5. List connections
                list_res = await client.get("/api/v1/integrations")
                assert list_res.status_code == 200
                assert list_res.json()["total"] == 1

                # 6. Verify active connection (no refresh needed yet)
                verify_res = await client.post(f"/api/v1/integrations/{conn_id}/verify")
                assert verify_res.status_code == 200
                assert verify_res.json()["token_refreshed"] is False
                assert verify_res.json()["account_email"] == "finsightuser@gmail.com"

                # 7. Force credential expiry and verify auto-refresh works
                cred = await fake_cred_repo.get_by_connection_id(uuid.UUID(conn_id))
                assert cred is not None
                cred.expires_at = datetime.now(UTC) - timedelta(minutes=5)

                refresh_res = await client.post(f"/api/v1/integrations/{conn_id}/verify")
                assert refresh_res.status_code == 200
                assert refresh_res.json()["token_refreshed"] is True

                # 8. Simulate revoked refresh token on next refresh
                cred.expires_at = datetime.now(UTC) - timedelta(minutes=5)
                state_flags["revoke_should_fail_next_refresh"] = True

                revoked_res = await client.post(f"/api/v1/integrations/{conn_id}/verify")
                assert revoked_res.status_code == 401

                status_res = await client.get(f"/api/v1/integrations/{conn_id}")
                assert status_res.status_code == 200
                assert status_res.json()["status"] == ConnectionStatus.REVOKED.value

                # 9. Reconnect, then explicitly disconnect
                reconnect_res = await client.get(
                    "/api/v1/integrations/gmail/callback",
                    params={"code": "google-code-2", "state": state_token},
                )
                assert reconnect_res.status_code == 200
                assert reconnect_res.json()["status"] == ConnectionStatus.ACTIVE.value

                del_res = await client.delete(f"/api/v1/integrations/{conn_id}")
                assert del_res.status_code == 200
                assert del_res.json()["remote_revoked"] is True
                assert del_res.json()["status"] == ConnectionStatus.REVOKED.value

                # 10. Verifying a disconnected connection returns 401
                post_del_verify = await client.post(f"/api/v1/integrations/{conn_id}/verify")
                assert post_del_verify.status_code == 401

                # 11. Frontend next_url validation & callback redirect flow
                evil_connect = await client.get(
                    "/api/v1/integrations/gmail/connect",
                    params={"next_url": "https://evil.example.com"},
                )
                assert evil_connect.status_code == 400

                fe_connect = await client.get(
                    "/api/v1/integrations/gmail/connect",
                    params={"next_url": "http://127.0.0.1:3000"},
                )
                assert fe_connect.status_code == 200
                fe_state = fe_connect.json()["state"]

                fe_err_cb = await client.get(
                    "/api/v1/integrations/gmail/callback",
                    params={"error": "access_denied", "state": fe_state},
                    follow_redirects=False,
                )
                assert fe_err_cb.status_code == 307
                assert fe_err_cb.headers["location"].startswith(
                    "http://127.0.0.1:3000?gmail_error="
                )

                fe_ok_cb = await client.get(
                    "/api/v1/integrations/gmail/callback",
                    params={"code": "google-code-3", "state": fe_state},
                    follow_redirects=False,
                )
                assert fe_ok_cb.status_code == 307
                assert "gmail_connected=1" in fe_ok_cb.headers["location"]
                assert "email=finsightuser%40gmail.com" in fe_ok_cb.headers["location"]
        finally:
            app.dependency_overrides.clear()
