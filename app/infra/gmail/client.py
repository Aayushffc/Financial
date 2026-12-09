"""Async Gmail REST API client."""

import asyncio
import base64
import binascii
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx

from app.core.exceptions import ExternalServiceError, UnauthorizedError

GMAIL_API_BASE_URL = "https://gmail.googleapis.com/gmail/v1"


class GmailHistoryExpiredError(ExternalServiceError):
    """Raised when a Gmail historyId cursor is too old and requires full list sync."""

    status_code = 410
    error_code = "gmail_history_expired"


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
    async def _client(self) -> AsyncGenerator[httpx.AsyncClient]:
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

    async def list_history_message_ids(
        self,
        access_token: str,
        *,
        start_history_id: str,
        max_results: int = 100,
        page_token: str | None = None,
    ) -> tuple[list[str], str | None, str | None]:
        """List message IDs added since ``start_history_id``.

        Returns ``(message_ids, next_page_token, latest_history_id)``.
        Raises :class:`GmailHistoryExpiredError` if Gmail returns HTTP 404.
        """
        params: dict[str, str | int] = {
            "startHistoryId": start_history_id,
            "historyTypes": "messageAdded",
            "maxResults": max_results,
        }
        if page_token:
            params["pageToken"] = page_token

        try:
            data = await self._request_json(
                "GET",
                "/users/me/history",
                access_token=access_token,
                params=params,
            )
        except ExternalServiceError as exc:
            if isinstance(exc.details, dict) and exc.details.get("status_code") == 404:
                raise GmailHistoryExpiredError(
                    "Gmail history cursor expired; full list sync required."
                ) from exc
            raise

        seen: set[str] = set()
        ids: list[str] = []
        for record in data.get("history") or []:
            if not isinstance(record, dict):
                continue
            for added in record.get("messagesAdded") or []:
                if not isinstance(added, dict):
                    continue
                msg = added.get("message")
                if isinstance(msg, dict) and isinstance(msg.get("id"), str):
                    msg_id = msg["id"]
                    if msg_id not in seen:
                        seen.add(msg_id)
                        ids.append(msg_id)

        next_page = data.get("nextPageToken")
        latest_history_id = data.get("historyId")
        return (
            ids,
            next_page if isinstance(next_page, str) else None,
            str(latest_history_id) if latest_history_id is not None else None,
        )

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

    async def get_attachment(
        self,
        access_token: str,
        message_id: str,
        attachment_id: str,
    ) -> bytes:
        """Fetch and decode a Gmail message attachment into raw bytes without disk writes."""
        data = await self._request_json(
            "GET",
            f"/users/me/messages/{message_id}/attachments/{attachment_id}",
            access_token=access_token,
        )
        encoded = data.get("data")
        if not isinstance(encoded, str) or not encoded:
            raise ExternalServiceError(
                "Gmail attachment response missing data payload.",
                details={"message_id": message_id, "attachment_id": attachment_id},
            )

        padded = encoded + "=" * (-len(encoded) % 4)
        try:
            return base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ExternalServiceError(
                "Gmail attachment data could not be base64url decoded.",
                details={"message_id": message_id, "attachment_id": attachment_id},
            ) from exc

    async def get_messages_batch(
        self,
        access_token: str,
        message_ids: Sequence[str],
        *,
        concurrency: int = 3,
        fmt: str = "full",
    ) -> list[dict[str, Any]]:
        """Fetch multiple Gmail messages with bounded concurrency."""
        if not message_ids:
            return []

        semaphore = asyncio.Semaphore(max(1, concurrency))

        async def _fetch(msg_id: str) -> dict[str, Any]:
            async with semaphore:
                return await self.get_message(access_token, msg_id, fmt=fmt)

        return list(await asyncio.gather(*(_fetch(msg_id) for msg_id in message_ids)))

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
        max_rate_limit_retries = 3
        response: httpx.Response | None = None

        for attempt in range(max_rate_limit_retries + 1):
            try:
                async with self._client() as client:
                    response = await client.request(method, url, headers=headers, params=params)
            except httpx.HTTPError as exc:
                if attempt < max_rate_limit_retries:
                    await asyncio.sleep(0.5 * (2**attempt))
                    continue
                raise ExternalServiceError(
                    "Failed to communicate with Gmail API.",
                    details={"path": path, "reason": str(exc)},
                ) from exc

            if response.status_code == 401:
                raise UnauthorizedError("Gmail access token is expired or unauthorized.")

            if response.status_code < 400:
                break

            err_message: str | None = None
            err_reason: str | None = None
            try:
                err_payload = response.json()
                if isinstance(err_payload, dict) and isinstance(err_payload.get("error"), dict):
                    err_obj = err_payload["error"]
                    if isinstance(err_obj.get("message"), str):
                        err_message = err_obj["message"]
                    errors_list = err_obj.get("errors")
                    if (
                        isinstance(errors_list, list)
                        and errors_list
                        and isinstance(errors_list[0], dict)
                        and isinstance(errors_list[0].get("reason"), str)
                    ):
                        err_reason = errors_list[0]["reason"]
            except ValueError:
                err_payload = None

            is_rate_limit = response.status_code == 429 or (
                response.status_code == 403
                and err_reason in {"rateLimitExceeded", "userRateLimitExceeded"}
            )
            if is_rate_limit and attempt < max_rate_limit_retries:
                retry_after_raw = response.headers.get("Retry-After")
                delay = 0.8 * (2**attempt)
                if retry_after_raw:
                    try:
                        delay = min(max(float(retry_after_raw), 0.5), 10.0)
                    except ValueError:
                        pass
                await asyncio.sleep(delay)
                continue

            details: dict[str, Any] = {"path": path, "status_code": response.status_code}
            if err_reason:
                details["gmail_error_reason"] = err_reason
            if err_message:
                details["gmail_error_message"] = err_message
            raise ExternalServiceError(
                "Gmail API returned an error.",
                details=details,
            )

        assert response is not None
        parsed = response.json()
        if not isinstance(parsed, dict):
            raise ExternalServiceError("Unexpected non-object response from Gmail API.")
        return parsed
