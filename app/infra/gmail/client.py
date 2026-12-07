"""Async Gmail REST API client."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx

from app.core.exceptions import ExternalServiceError, UnauthorizedError

GMAIL_API_BASE_URL = "https://gmail.googleapis.com/gmail/v1"


@dataclass(frozen=True, slots=True)
class GmailProfile:
    """Gmail mailbox profile metadata returned by ``users.getProfile``."""

    email_address: str
    messages_total: int = 0
    threads_total: int = 0
    history_id: str | None = None


class GmailClient:
    """Thin async HTTP client for Gmail API operations."""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self._http_client = http_client
        self._timeout_seconds = timeout_seconds

    @asynccontextmanager
    async def _client(self) -> AsyncIterator[httpx.AsyncClient]:
        if self._http_client is not None:
            yield self._http_client
            return
        async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
            yield client

    async def get_profile(self, access_token: str) -> GmailProfile:
        """Fetch the authenticated Gmail user's profile and current history cursor."""
        data = await self._request_json("GET", "/users/me/profile", access_token=access_token)
        email_address = data.get("emailAddress")
        if not isinstance(email_address, str) or not email_address:
            raise ExternalServiceError("Gmail profile response missing emailAddress.")

        history_id = data.get("historyId")
        return GmailProfile(
            email_address=email_address.strip().lower(),
            messages_total=int(data.get("messagesTotal", 0)),
            threads_total=int(data.get("threadsTotal", 0)),
            history_id=str(history_id) if history_id is not None else None,
        )

    async def list_message_ids(
        self,
        access_token: str,
        *,
        query: str | None = None,
        max_results: int = 50,
        page_token: str | None = None,
    ) -> tuple[list[str], str | None]:
        """List Gmail message IDs matching an optional search query."""
        params: dict[str, str | int] = {"maxResults": max_results}
        if query:
            params["q"] = query
        if page_token:
            params["pageToken"] = page_token

        data = await self._request_json(
            "GET",
            "/users/me/messages",
            access_token=access_token,
            params=params,
        )
        raw_messages = data.get("messages") or []
        ids = [
            msg["id"]
            for msg in raw_messages
            if isinstance(msg, dict) and isinstance(msg.get("id"), str)
        ]
        next_page = data.get("nextPageToken")
        return ids, next_page if isinstance(next_page, str) else None

    async def get_message(
        self,
        access_token: str,
        message_id: str,
        *,
        fmt: str = "full",
    ) -> dict[str, Any]:
        """Fetch a single Gmail message payload by ID."""
        return await self._request_json(
            "GET",
            f"/users/me/messages/{message_id}",
            access_token=access_token,
            params={"format": fmt},
        )

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        access_token: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{GMAIL_API_BASE_URL}{path}"
        headers = {"Authorization": f"Bearer {access_token}"}
        try:
            async with self._client() as client:
                response = await client.request(method, url, headers=headers, params=params)
        except httpx.HTTPError as exc:
            raise ExternalServiceError(
                "Failed to communicate with Gmail API.",
                details={"path": path, "reason": str(exc)},
            ) from exc

        if response.status_code == 401:
            raise UnauthorizedError("Gmail access token is expired or unauthorized.")
        if response.status_code >= 400:
            raise ExternalServiceError(
                "Gmail API returned an error.",
                details={"path": path, "status_code": response.status_code},
            )

        parsed = response.json()
        if not isinstance(parsed, dict):
            raise ExternalServiceError("Unexpected non-object response from Gmail API.")
        return parsed
