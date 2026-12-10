"""API & unit tests for Phase 6 prerequisite JWT Auth, Google Sign-In, and Dashboard Insights."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from app.api.dependencies import get_current_user, get_jwt_user
from app.api.v1.endpoints.auth import get_auth_service
from app.api.v1.endpoints.insights import get_insights_service
from app.api.v1.endpoints.integrations import get_integration_service
from app.core.exceptions import UnauthorizedError
from app.core.security import (
    create_access_token,
    hash_password,
    verify_access_token,
    verify_password,
)
from app.db.session import get_db_session
from app.infra.gmail import GmailProfile, OAuthTokens
from app.main import app
from app.models.financial_connection import ConnectionProvider, ConnectionStatus
from app.models.user import User
from app.schemas.account import AccountBalanceSummaryResponse
from app.schemas.insights import DashboardOverviewResponse
from app.services.auth_service import AuthService
from app.services.integration_service import IntegrationService


def _stamp_user(user: User) -> User:
    now = datetime.now(UTC)
    if getattr(user, "id", None) is None:
        user.id = uuid.uuid4()
    if getattr(user, "created_at", None) is None:
        user.created_at = now
    user.updated_at = now
    return user


class _FakeSession:
    async def commit(self) -> None:
        return None

    async def flush(self) -> None:
        return None

    async def refresh(self, obj: Any, *, attribute_names: list[str] | None = None) -> None:
        _ = (obj, attribute_names)
        return None


class _FakeUserRepo:
    def __init__(self) -> None:
        self.by_id: dict[uuid.UUID, User] = {}
        self.by_email: dict[str, User] = {}

    async def get_by_email(self, email: str) -> User | None:
        return self.by_email.get(email.strip().lower())

    async def get_by_id(self, entity_id: uuid.UUID) -> User | None:
        return self.by_id.get(entity_id)

    async def add(self, user: User) -> User:
        _stamp_user(user)
        self.by_id[user.id] = user
        self.by_email[user.email] = user
        return user

    async def get_or_create_user(
        self,
        *,
        email: str,
        full_name: str | None = None,
        default_currency: str = "INR",
        timezone: str = "Asia/Kolkata",
    ) -> tuple[User, bool]:
        existing = await self.get_by_email(email)
        if existing is not None:
            return existing, False
        created = User(
            email=email.strip().lower(),
            full_name=full_name,
            default_currency=default_currency,
            timezone=timezone,
            is_active=True,
        )
        await self.add(created)
        return created, True

    async def flush(self) -> None:
        return None


@pytest.mark.asyncio
async def test_current_user_requires_authentication() -> None:
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": []})

    with pytest.raises(UnauthorizedError, match="Authentication credentials"):
        await get_current_user(request, cast(AsyncSession, _FakeSession()))


def test_password_scrypt_and_jwt_token_roundtrip() -> None:
    hashed = hash_password("StrongPass!123")
    assert verify_password("StrongPass!123", hashed) is True
    assert verify_password("wrong", hashed) is False

    uid = uuid.uuid4()
    token, expires_in = create_access_token(user_id=uid, email="User@Example.com")
    assert expires_in >= 60
    claims = verify_access_token(token)
    assert claims["sub"] == str(uid)
    assert claims["email"] == "user@example.com"


@pytest.mark.asyncio
async def test_auth_register_login_me_and_google_login_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_session: Any = _FakeSession()
    fake_user_repo: Any = _FakeUserRepo()

    auth_svc = AuthService(fake_session)
    auth_svc.user_repo = fake_user_repo

    class _FakeOAuthClient:
        scopes = ["https://www.googleapis.com/auth/gmail.readonly"]

        def build_authorization_url(self, *, state: str, login_hint: str | None = None) -> str:
            _ = login_hint
            return f"https://accounts.google.com/o/oauth2/v2/auth?state={state}"

        async def exchange_code(self, code: str) -> OAuthTokens:
            assert code == "google-auth-code"
            return OAuthTokens(
                access_token="access-123",
                refresh_token="refresh-456",
                expires_in=3600,
                scope="https://www.googleapis.com/auth/gmail.readonly",
            )

    class _FakeGmailClient:
        async def get_profile(self, access_token: str) -> GmailProfile:
            assert access_token == "access-123"
            return GmailProfile(
                email_address="google.user@gmail.com",
                messages_total=120,
                threads_total=65,
                history_id="999001",
            )

    class _FakeConnRepo:
        def __init__(self) -> None:
            self.items: dict[uuid.UUID, Any] = {}

        async def get_by_user_provider_email(
            self,
            *,
            user_id: uuid.UUID,
            provider: ConnectionProvider,
            account_email: str,
        ) -> Any:
            for conn in self.items.values():
                if (
                    conn.user_id == user_id
                    and conn.provider == provider
                    and conn.account_email == account_email
                ):
                    return conn
            return None

        async def create_connection(
            self,
            *,
            user_id: uuid.UUID,
            provider: ConnectionProvider,
            account_email: str,
            external_account_id: str,
            display_name: str,
            status: ConnectionStatus,
            scopes: list[str],
        ) -> Any:
            conn_id = uuid.uuid4()
            now = datetime.now(UTC)

            class _ConnObj:
                id = conn_id
                created_at = now
                updated_at = now
                sync_cursor: str | None = None
                last_synced_at: datetime | None = None
                last_error: str | None = None

            obj: Any = _ConnObj()
            obj.user_id = user_id
            obj.provider = provider
            obj.account_email = account_email
            obj.external_account_id = external_account_id
            obj.display_name = display_name
            obj.status = status
            obj.scopes = scopes
            self.items[conn_id] = obj
            return obj

        async def get_by_id_for_user(
            self,
            connection_id: uuid.UUID,
            user_id: uuid.UUID,
            *,
            include_credential: bool = False,
        ) -> Any:
            _ = include_credential
            conn = self.items.get(connection_id)
            if conn and conn.user_id == user_id:
                return conn
            return None

        async def flush(self) -> None:
            return None

    class _FakeCredRepo:
        async def upsert_for_connection(self, **kwargs: Any) -> None:
            _ = kwargs
            return None

    integration_svc = IntegrationService(
        fake_session,
        oauth_client=_FakeOAuthClient(),  # type: ignore[arg-type]
        gmail_client=_FakeGmailClient(),  # type: ignore[arg-type]
    )
    integration_svc.user_repo = fake_user_repo
    integration_svc.connection_repo = _FakeConnRepo()  # type: ignore[assignment]
    integration_svc.credential_repo = _FakeCredRepo()  # type: ignore[assignment]

    async def _override_session() -> Any:
        yield fake_session

    def _fake_repo_factory(session: Any) -> Any:
        _ = session
        return fake_user_repo

    monkeypatch.setattr(
        "app.api.dependencies.UserRepository",
        _fake_repo_factory,
    )

    app.dependency_overrides[get_db_session] = _override_session
    app.dependency_overrides[get_auth_service] = lambda: auth_svc
    app.dependency_overrides[get_integration_service] = lambda: integration_svc

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            # 1. /auth/me without token fails cleanly with 401
            unauth = await client.get("/api/v1/auth/me")
            assert unauth.status_code == 401

            # 2. Register new user
            reg = await client.post(
                "/api/v1/auth/register",
                json={
                    "email": "alice@finsight.local",
                    "password": "Password123!",
                    "full_name": "Alice Test",
                    "default_currency": "INR",
                },
            )
            assert reg.status_code == 201
            reg_data = reg.json()
            token = reg_data["access_token"]
            assert reg_data["user"]["email"] == "alice@finsight.local"
            assert reg_data["user"]["has_password"] is True

            # 3. Duplicate registration fails with 409
            dup = await client.post(
                "/api/v1/auth/register",
                json={"email": "alice@finsight.local", "password": "Password123!"},
            )
            assert dup.status_code == 409

            # 4. Login works & updates profile via JWT
            login = await client.post(
                "/api/v1/auth/login",
                json={"email": "alice@finsight.local", "password": "Password123!"},
            )
            assert login.status_code == 200

            me = await client.get(
                "/api/v1/auth/me",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert me.status_code == 200
            assert me.json()["full_name"] == "Alice Test"

            patched = await client.patch(
                "/api/v1/auth/me",
                json={"full_name": "Alice Updated", "default_currency": "USD"},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert patched.status_code == 200
            assert patched.json()["full_name"] == "Alice Updated"
            assert patched.json()["default_currency"] == "USD"

            # 5. Google Sign-In unified flow returns JWT in callback
            g_start = await client.get("/api/v1/auth/google/start")
            assert g_start.status_code == 200
            state = parse_qs(urlsplit(g_start.json()["authorization_url"]).query)["state"][0]

            g_cb = await client.get(
                "/api/v1/integrations/gmail/callback",
                params={"code": "google-auth-code", "state": state},
            )
            assert g_cb.status_code == 200
            g_data = g_cb.json()
            assert g_data["user"]["email"] == "google.user@gmail.com"
            assert g_data["connection_id"] is not None
            assert verify_access_token(g_data["access_token"])["email"] == "google.user@gmail.com"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_insights_dashboard_endpoint_returns_structured_overview() -> None:
    user = _stamp_user(
        User(email="dash@example.com", full_name="Dash User", default_currency="INR")
    )

    class _FakeInsightsSvc:
        async def get_dashboard_overview(
            self,
            current_user: User,
            *,
            months: int = 6,
        ) -> DashboardOverviewResponse:
            assert current_user.id == user.id
            assert months == 6
            return DashboardOverviewResponse(
                as_of=datetime.now(UTC),
                primary_currency="INR",
                balance_summary=AccountBalanceSummaryResponse(
                    liquid_assets_by_type={"bank": Decimal("50000.00")},
                    total_liquid_assets=Decimal("50000.00"),
                    credit_card_outstanding=Decimal("5000.00"),
                    total_credit_limit=Decimal("100000.00"),
                    total_available_credit=Decimal("95000.00"),
                    net_position=Decimal("45000.00"),
                    active_account_count=2,
                ),
                monthly_income=Decimal("80000.00"),
                monthly_expenses=Decimal("15000.00"),
                monthly_refunds=Decimal("500.00"),
                net_cashflow=Decimal("65500.00"),
                previous_month_expenses=Decimal("12000.00"),
                expense_change_percent=Decimal("25.00"),
            )

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_jwt_user] = lambda: user
    app.dependency_overrides[get_insights_service] = lambda: _FakeInsightsSvc()

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            resp = await client.get("/api/v1/insights/dashboard")
            assert resp.status_code == 200
            data = resp.json()
            assert data["primary_currency"] == "INR"
            assert data["balance_summary"]["net_position"] == "45000.00"
            assert data["expense_change_percent"] == "25.00"
    finally:
        app.dependency_overrides.clear()
