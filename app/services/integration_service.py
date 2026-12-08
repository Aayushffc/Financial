"""Business logic for connecting, refreshing, verifying, and disconnecting integrations."""

import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import BadRequestError, NotFoundError, UnauthorizedError
from app.core.security import (
    create_access_token,
    create_oauth_state,
    decrypt_secret,
    encrypt_secret,
    verify_oauth_state,
)
from app.infra.gmail import (
    GmailClient,
    GmailProfile,
    GoogleOAuthClient,
    OAuthRevokedError,
)
from app.models.financial_connection import (
    ConnectionProvider,
    ConnectionStatus,
    FinancialConnection,
)
from app.models.user import User
from app.repositories import (
    FinancialConnectionRepository,
    OAuthCredentialRepository,
    UserRepository,
)
from app.schemas.auth import AuthTokenResponse
from app.schemas.integration import GmailConnectResponse
from app.services.auth_service import serialize_user_profile

TOKEN_REFRESH_BUFFER = timedelta(seconds=60)


class IntegrationService:
    """Orchestrates external OAuth connections and encrypted credential lifecycles."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        oauth_client: GoogleOAuthClient | None = None,
        gmail_client: GmailClient | None = None,
    ) -> None:
        self.session = session
        self.oauth_client = oauth_client or GoogleOAuthClient()
        self.gmail_client = gmail_client or GmailClient()
        self.user_repo = UserRepository(session)
        self.connection_repo = FinancialConnectionRepository(session)
        self.credential_repo = OAuthCredentialRepository(session)

    @staticmethod
    def validate_next_url(next_url: str | None) -> str | None:
        """Ensure an optional frontend redirect URL matches allowed origins."""
        if not next_url:
            return None
        parsed = urlsplit(next_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        allowed_origins = set(settings.CORS_ORIGINS) | {settings.FRONTEND_URL}
        if parsed.scheme not in {"http", "https"} or origin not in allowed_origins:
            raise BadRequestError("Untrusted frontend redirect URL.")
        return next_url

    @staticmethod
    def extract_next_url(state: str | None) -> str | None:
        """Best-effort extraction of a validated ``next_url`` from a signed state token."""
        if not state:
            return None
        try:
            payload = verify_oauth_state(state)
            raw_next = payload.get("next_url")
            if isinstance(raw_next, str):
                return IntegrationService.validate_next_url(raw_next)
        except (ValueError, BadRequestError):
            return None
        return None

    def start_gmail_connect(
        self,
        user: User,
        *,
        login_hint: str | None = None,
        next_url: str | None = None,
    ) -> GmailConnectResponse:
        """Generate a CSRF-protected Google OAuth consent URL for a user."""
        safe_next_url = self.validate_next_url(next_url)
        state_payload: dict[str, str] = {
            "user_id": str(user.id),
            "provider": ConnectionProvider.GMAIL.value,
        }
        if safe_next_url is not None:
            state_payload["next_url"] = safe_next_url

        state = create_oauth_state(state_payload)
        authorization_url = self.oauth_client.build_authorization_url(
            state=state,
            login_hint=login_hint,
        )
        return GmailConnectResponse(
            provider=ConnectionProvider.GMAIL,
            authorization_url=authorization_url,
            state=state,
        )

    def start_google_login(
        self,
        *,
        login_hint: str | None = None,
        next_url: str | None = None,
    ) -> GmailConnectResponse:
        """Generate a Google OAuth URL for unified Sign-In + Gmail connection."""
        safe_next_url = self.validate_next_url(next_url)
        state_payload: dict[str, str] = {
            "mode": "google_login",
            "provider": ConnectionProvider.GMAIL.value,
        }
        if safe_next_url is not None:
            state_payload["next_url"] = safe_next_url

        state = create_oauth_state(state_payload)
        authorization_url = self.oauth_client.build_authorization_url(
            state=state,
            login_hint=login_hint,
        )
        return GmailConnectResponse(
            provider=ConnectionProvider.GMAIL,
            authorization_url=authorization_url,
            state=state,
        )

    async def _persist_gmail_connection(
        self,
        *,
        user: User,
        code: str,
    ) -> FinancialConnection:
        """Exchange Google code, verify Gmail profile, and save encrypted credentials."""
        tokens = await self.oauth_client.exchange_code(code)
        profile = await self.gmail_client.get_profile(tokens.access_token)

        granted_scopes = (
            tokens.scope.split() if tokens.scope else list(self.oauth_client.scopes)
        )
        now = datetime.now(UTC)
        expires_at = tokens.compute_expires_at(now=now)

        connection = await self.connection_repo.get_by_user_provider_email(
            user_id=user.id,
            provider=ConnectionProvider.GMAIL,
            account_email=profile.email_address,
        )
        if connection is None:
            connection = await self.connection_repo.create_connection(
                user_id=user.id,
                provider=ConnectionProvider.GMAIL,
                account_email=profile.email_address,
                external_account_id=profile.email_address,
                display_name=profile.email_address,
                status=ConnectionStatus.ACTIVE,
                scopes=granted_scopes,
            )
            connection.sync_cursor = profile.history_id
        else:
            connection.status = ConnectionStatus.ACTIVE
            connection.scopes = granted_scopes
            connection.last_error = None
            if connection.sync_cursor is None and profile.history_id is not None:
                connection.sync_cursor = profile.history_id
            await self.connection_repo.flush()

        await self.credential_repo.upsert_for_connection(
            connection_id=connection.id,
            encrypted_access_token=encrypt_secret(tokens.access_token),
            encrypted_refresh_token=(
                encrypt_secret(tokens.refresh_token) if tokens.refresh_token else None
            ),
            token_type=tokens.token_type,
            expires_at=expires_at,
            scope=tokens.scope,
            last_refreshed_at=now,
        )
        await self.session.commit()

        loaded = await self.connection_repo.get_by_id_for_user(
            connection.id,
            user.id,
            include_credential=True,
        )
        assert loaded is not None
        return loaded

    async def handle_gmail_callback(
        self,
        *,
        code: str | None,
        state: str | None,
        error: str | None = None,
    ) -> tuple[FinancialConnection, str | None]:
        """Validate callback state, exchange code for tokens, and persist the connection."""
        connection, next_url, _ = await self.handle_oauth_callback(
            code=code,
            state=state,
            error=error,
        )
        return connection, next_url

    async def handle_oauth_callback(
        self,
        *,
        code: str | None,
        state: str | None,
        error: str | None = None,
    ) -> tuple[FinancialConnection, str | None, AuthTokenResponse | None]:
        """Handle both connected-user Gmail OAuth and Sign-In with Google flows."""
        if error:
            raise BadRequestError(
                f"Google OAuth authorization was denied or failed: {error}.",
                details={"oauth_error": error},
            )
        if not code or not state:
            raise BadRequestError("Missing required OAuth 'code' or 'state' query parameter.")

        try:
            state_payload = verify_oauth_state(state)
        except ValueError as exc:
            raise BadRequestError(str(exc)) from exc

        if state_payload.get("provider") != ConnectionProvider.GMAIL.value:
            raise BadRequestError("OAuth state provider mismatch.")

        raw_next_url = state_payload.get("next_url")
        next_url = (
            self.validate_next_url(raw_next_url) if isinstance(raw_next_url, str) else None
        )

        if state_payload.get("mode") == "google_login":
            tokens = await self.oauth_client.exchange_code(code)
            profile = await self.gmail_client.get_profile(tokens.access_token)
            display_name = profile.email_address.split("@", 1)[0].replace(".", " ").title()
            user, _ = await self.user_repo.get_or_create_dev_user(
                email=profile.email_address,
                full_name=display_name,
                default_currency=settings.DEFAULT_CURRENCY,
                timezone=settings.DEFAULT_TIMEZONE,
            )
            if not user.is_active:
                raise UnauthorizedError("User account is inactive.")

            granted_scopes = (
                tokens.scope.split() if tokens.scope else list(self.oauth_client.scopes)
            )
            now = datetime.now(UTC)
            expires_at = tokens.compute_expires_at(now=now)
            connection = await self.connection_repo.get_by_user_provider_email(
                user_id=user.id,
                provider=ConnectionProvider.GMAIL,
                account_email=profile.email_address,
            )
            if connection is None:
                connection = await self.connection_repo.create_connection(
                    user_id=user.id,
                    provider=ConnectionProvider.GMAIL,
                    account_email=profile.email_address,
                    external_account_id=profile.email_address,
                    display_name=profile.email_address,
                    status=ConnectionStatus.ACTIVE,
                    scopes=granted_scopes,
                )
                connection.sync_cursor = profile.history_id
            else:
                connection.status = ConnectionStatus.ACTIVE
                connection.scopes = granted_scopes
                connection.last_error = None
                await self.connection_repo.flush()

            await self.credential_repo.upsert_for_connection(
                connection_id=connection.id,
                encrypted_access_token=encrypt_secret(tokens.access_token),
                encrypted_refresh_token=(
                    encrypt_secret(tokens.refresh_token) if tokens.refresh_token else None
                ),
                token_type=tokens.token_type,
                expires_at=expires_at,
                scope=tokens.scope,
                last_refreshed_at=now,
            )
            await self.session.commit()
            await self.session.refresh(user)
            loaded = await self.connection_repo.get_by_id_for_user(
                connection.id,
                user.id,
                include_credential=True,
            )
            assert loaded is not None
            jwt_token, expires_in = create_access_token(user_id=user.id, email=user.email)
            auth_response = AuthTokenResponse(
                access_token=jwt_token,
                expires_in_seconds=expires_in,
                user=serialize_user_profile(user),
                connection_id=loaded.id,
            )
            return loaded, next_url, auth_response

        raw_user_id = state_payload.get("user_id")
        try:
            user_id = uuid.UUID(str(raw_user_id))
        except ValueError as exc:
            raise BadRequestError("OAuth state contains an invalid user_id.") from exc

        existing_user = await self.user_repo.get_by_id(user_id)
        if existing_user is None or not existing_user.is_active:
            raise UnauthorizedError("FinSight user for this OAuth flow was not found or inactive.")

        loaded = await self._persist_gmail_connection(user=existing_user, code=code)
        return loaded, next_url, None

    async def list_connections(
        self,
        user: User,
        *,
        provider: ConnectionProvider | None = None,
    ) -> list[FinancialConnection]:
        """List all external connections owned by ``user``."""
        return await self.connection_repo.list_by_user(user.id, provider=provider)

    async def get_connection(self, user: User, connection_id: uuid.UUID) -> FinancialConnection:
        """Retrieve a single user-owned connection or raise NotFoundError."""
        connection = await self.connection_repo.get_by_id_for_user(
            connection_id,
            user.id,
            include_credential=True,
        )
        if connection is None:
            raise NotFoundError("Financial connection not found.")
        return connection

    async def get_valid_access_token(
        self,
        connection: FinancialConnection,
        *,
        force_refresh: bool = False,
    ) -> tuple[str, bool]:
        """Return a valid plaintext access token, refreshing and re-encrypting if needed."""
        cred = connection.oauth_credential
        if cred is None or connection.status == ConnectionStatus.REVOKED:
            raise UnauthorizedError("Connection has no active credentials. Please reconnect Gmail.")

        now = datetime.now(UTC)
        is_expiring = cred.expires_at is not None and cred.expires_at <= now + TOKEN_REFRESH_BUFFER
        if not force_refresh and not is_expiring:
            return decrypt_secret(cred.encrypted_access_token), False

        if not cred.encrypted_refresh_token:
            await self.connection_repo.update_status(
                connection,
                status=ConnectionStatus.EXPIRED,
                last_error="Access token expired and no refresh token is available.",
            )
            await self.session.commit()
            raise UnauthorizedError("Gmail token expired. Please reconnect your account.")

        refresh_token = decrypt_secret(cred.encrypted_refresh_token)
        try:
            tokens = await self.oauth_client.refresh_access_token(refresh_token)
        except OAuthRevokedError as exc:
            await self.connection_repo.update_status(
                connection,
                status=ConnectionStatus.REVOKED,
                last_error=exc.message,
            )
            await self.session.commit()
            raise

        refreshed_at = datetime.now(UTC)
        await self.credential_repo.upsert_for_connection(
            connection_id=connection.id,
            encrypted_access_token=encrypt_secret(tokens.access_token),
            encrypted_refresh_token=(
                encrypt_secret(tokens.refresh_token) if tokens.refresh_token else None
            ),
            token_type=tokens.token_type,
            expires_at=tokens.compute_expires_at(now=refreshed_at),
            scope=tokens.scope,
            last_refreshed_at=refreshed_at,
        )
        await self.connection_repo.update_status(
            connection,
            status=ConnectionStatus.ACTIVE,
            last_error=None,
        )
        await self.session.commit()
        return tokens.access_token, True

    async def verify_gmail_connection(
        self,
        user: User,
        connection_id: uuid.UUID,
    ) -> tuple[FinancialConnection, GmailProfile, bool]:
        """Verify Gmail connectivity and auto-refresh expired access tokens if needed."""
        connection = await self.get_connection(user, connection_id)
        if connection.provider != ConnectionProvider.GMAIL:
            raise BadRequestError("Verification is only supported for Gmail connections.")

        access_token, refreshed = await self.get_valid_access_token(connection)
        try:
            profile = await self.gmail_client.get_profile(access_token)
        except UnauthorizedError:
            access_token, refreshed = await self.get_valid_access_token(
                connection,
                force_refresh=True,
            )
            profile = await self.gmail_client.get_profile(access_token)

        if connection.sync_cursor is None and profile.history_id is not None:
            connection.sync_cursor = profile.history_id
            await self.session.commit()

        return connection, profile, refreshed

    async def disconnect_connection(
        self,
        user: User,
        connection_id: uuid.UUID,
    ) -> tuple[FinancialConnection, bool]:
        """Revoke stored OAuth tokens (best-effort) and mark the connection revoked."""
        connection = await self.get_connection(user, connection_id)
        cred = connection.oauth_credential

        remote_revoked = False
        if cred is not None:
            token_to_revoke = (
                decrypt_secret(cred.encrypted_refresh_token)
                if cred.encrypted_refresh_token
                else decrypt_secret(cred.encrypted_access_token)
            )
            remote_revoked = await self.oauth_client.revoke_token(token_to_revoke)
            await self.credential_repo.delete_by_connection_id(connection.id)

        await self.connection_repo.update_status(
            connection,
            status=ConnectionStatus.REVOKED,
            last_error=None,
        )
        await self.session.commit()
        return connection, remote_revoked
