"""Async LLM client for structured extraction and advisory workflows (Groq)."""

import asyncio
import json
import re
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx

from app.core.config import settings
from app.core.exceptions import ExternalServiceError

GROQ_CHAT_COMPLETIONS_URL = "https://api.groq.com/openai/v1/chat/completions"


@dataclass(frozen=True, slots=True)
class LLMTokenUsage:
    """Token accounting metadata returned by an LLM chat completion."""

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0


@dataclass(frozen=True, slots=True)
class LLMToolCompletion:
    """Structured message returned by Groq chat completions with optional tool calls."""

    content: str | None
    tool_calls: list[dict[str, Any]]
    raw_message: dict[str, Any]
    finish_reason: str | None = None
    usage: LLMTokenUsage = LLMTokenUsage()


class GroqLLMClient:
    """Thin async HTTP client for Groq's OpenAI-compatible Chat Completions API."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 30.0,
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

    async def _post_completion(
        self,
        payload: dict[str, Any],
    ) -> tuple[dict[str, Any], str | None, LLMTokenUsage]:
        """Execute a Groq Chat Completions request and return (message, finish_reason, usage)."""
        if not self.api_key:
            raise ExternalServiceError("Groq API key is not configured.")

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        max_retries = 2
        response: httpx.Response | None = None
        for attempt in range(max_retries + 1):
            try:
                async with self._client() as client:
                    response = await client.post(
                        GROQ_CHAT_COMPLETIONS_URL,
                        json=payload,
                        headers=headers,
                    )
            except httpx.HTTPError as exc:
                if attempt < max_retries:
                    await asyncio.sleep(0.5 * (2**attempt))
                    continue
                raise ExternalServiceError(
                    "Failed to reach Groq LLM endpoint.",
                    details={"reason": str(exc)},
                ) from exc

            if response.status_code < 400:
                break

            is_transient = response.status_code in {429, 500, 502, 503, 504}
            if is_transient and attempt < max_retries:
                retry_after = response.headers.get("Retry-After")
                delay = 0.75 * (2**attempt)
                if retry_after:
                    try:
                        delay = min(max(float(retry_after), 0.25), 5.0)
                    except ValueError:
                        pass
                await asyncio.sleep(delay)
                continue

            err_msg: str | None = None
            try:
                err_body = response.json()
                if isinstance(err_body, dict) and isinstance(err_body.get("error"), dict):
                    raw_msg = err_body["error"].get("message")
                    if isinstance(raw_msg, str):
                        err_msg = raw_msg
            except ValueError:
                err_msg = None

            details: dict[str, Any] = {"status_code": response.status_code}
            if err_msg:
                details["groq_error"] = err_msg
            raise ExternalServiceError(
                "Groq LLM request failed.",
                details=details,
            )

        assert response is not None
        body = response.json()
        choices = body.get("choices") if isinstance(body, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ExternalServiceError("Groq response contained no choices.")

        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise ExternalServiceError("Groq response choice contained no message object.")

        finish_raw = choices[0].get("finish_reason")
        finish_reason = finish_raw if isinstance(finish_raw, str) else None

        usage_raw = body.get("usage") if isinstance(body, dict) else None
        if isinstance(usage_raw, dict):
            in_tok = int(usage_raw.get("prompt_tokens") or 0)
            out_tok = int(usage_raw.get("completion_tokens") or 0)
            tot_tok = int(usage_raw.get("total_tokens") or (in_tok + out_tok))
            usage = LLMTokenUsage(
                input_tokens=max(in_tok, 0),
                output_tokens=max(out_tok, 0),
                total_tokens=max(tot_tok, 0),
            )
        else:
            usage = LLMTokenUsage()
        return message, finish_reason, usage

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        """Request a structured JSON object completion from Groq."""
        payload: dict[str, Any] = {
            "model": self.model,
            "temperature": temperature,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        message, _, _ = await self._post_completion(payload)
        content = message.get("content")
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

    async def chat_with_tools(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = "auto",
        temperature: float = 0.0,
    ) -> LLMToolCompletion:
        """Request a tool-capable chat completion from Groq for LangGraph orchestration."""
        payload: dict[str, Any] = {
            "model": self.model,
            "temperature": temperature,
            "messages": messages,
        }
        if tools:
            payload["tools"] = tools
            if tool_choice is not None:
                payload["tool_choice"] = tool_choice

        message, finish_reason, usage = await self._post_completion(payload)
        raw_content = message.get("content")
        content = (
            raw_content.strip()
            if isinstance(raw_content, str) and raw_content.strip()
            else None
        )

        raw_tool_calls = message.get("tool_calls")
        tool_calls: list[dict[str, Any]] = []
        if isinstance(raw_tool_calls, list):
            for item in raw_tool_calls:
                if isinstance(item, dict):
                    tool_calls.append(item)

        if content is None and not tool_calls:
            raise ExternalServiceError("Groq response contained neither content nor tool calls.")

        assistant_msg: dict[str, Any] = {"role": "assistant"}
        if content is not None:
            assistant_msg["content"] = content
        if tool_calls:
            assistant_msg["tool_calls"] = tool_calls

        return LLMToolCompletion(
            content=content,
            tool_calls=tool_calls,
            raw_message=assistant_msg,
            finish_reason=finish_reason,
            usage=usage,
        )
