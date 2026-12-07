"""Async LLM client for structured extraction and advisory workflows (Groq)."""

import json
import re
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import httpx

from app.core.config import settings
from app.core.exceptions import ExternalServiceError

GROQ_CHAT_COMPLETIONS_URL = "https://api.groq.com/openai/v1/chat/completions"


class GroqLLMClient:
    """Thin async HTTP client for Groq's OpenAI-compatible Chat Completions API."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 20.0,
    ) -> None:
        self.api_key = api_key if api_key is not None else settings.GROQ_API_KEY
        self.model = model or settings.LLM_MODEL
        self._http_client = http_client
        self._timeout_seconds = timeout_seconds

    @property
    def is_configured(self) -> bool:
        """Return True when a Groq API key is available."""
        return bool(self.api_key)

    @asynccontextmanager
    async def _client(self) -> AsyncGenerator[httpx.AsyncClient]:
        if self._http_client is not None:
            yield self._http_client
            return
        async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
            yield client

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        """Request a structured JSON object completion from Groq."""
        if not self.api_key:
            raise ExternalServiceError("Groq API key is not configured.")

        payload: dict[str, Any] = {
            "model": self.model,
            "temperature": temperature,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        try:
            async with self._client() as client:
                response = await client.post(
                    GROQ_CHAT_COMPLETIONS_URL,
                    json=payload,
                    headers=headers,
                )
        except httpx.HTTPError as exc:
            raise ExternalServiceError(
                "Failed to reach Groq LLM endpoint.",
                details={"reason": str(exc)},
            ) from exc

        if response.status_code >= 400:
            raise ExternalServiceError(
                "Groq LLM request failed.",
                details={"status_code": response.status_code},
            )

        body = response.json()
        choices = body.get("choices") if isinstance(body, dict) else None
        if not isinstance(choices, list) or not choices:
            raise ExternalServiceError("Groq response contained no choices.")

        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise ExternalServiceError("Groq response message content was empty.")

        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip(), flags=re.IGNORECASE)
        try:
            parsed = json.loads(cleaned)
        except ValueError as exc:
            raise ExternalServiceError("Groq returned invalid JSON.") from exc

        if not isinstance(parsed, dict):
            raise ExternalServiceError("Groq JSON output must be an object.")
        return parsed
