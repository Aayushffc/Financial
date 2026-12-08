"""Async Gemini embedding client for RAG documents and queries."""

import asyncio
import math
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any, Literal

import httpx

from app.core.config import settings
from app.core.exceptions import ExternalServiceError

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"

EmbeddingTaskType = Literal["RETRIEVAL_DOCUMENT", "RETRIEVAL_QUERY"]


def _l2_normalize(values: list[float]) -> list[float]:
    """Normalize a vector to unit L2 length for exact cosine similarity scoring."""
    norm = math.sqrt(sum(v * v for v in values))
    if norm <= 0.0:
        return values
    return [v / norm for v in values]


class GeminiEmbeddingClient:
    """Thin async HTTP client for Google Gemini's ``embedContent`` and ``batchEmbedContents``."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        dimensions: int | None = None,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
    ) -> None:
        self.api_key = api_key if api_key is not None else settings.GEMINI_API_KEY
        self.model = model or settings.EMBEDDING_MODEL
        self.dimensions = dimensions or settings.EMBEDDING_DIMENSIONS
        self.embedding_version = f"v1-{self.dimensions}"
        self._http_client = http_client
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries

    @property
    def is_configured(self) -> bool:
        """Return True when a Gemini API key is configured."""
        return bool(self.api_key)

    @asynccontextmanager
    async def _client(self) -> AsyncGenerator[httpx.AsyncClient]:
        if self._http_client is not None:
            yield self._http_client
            return
        async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
            yield client

    async def _post_with_retry(self, url: str, payload: dict[str, Any]) -> dict[str, Any]:
        """POST JSON to Gemini Embeddings API with retry on 429/5xx rate limits."""
        if not self.api_key:
            raise ExternalServiceError("Gemini API key is not configured.")

        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
        }
        last_status: int | None = None
        last_reason = "unknown"

        for attempt in range(self._max_retries + 1):
            try:
                async with self._client() as client:
                    response = await client.post(url, json=payload, headers=headers)
            except httpx.HTTPError as exc:
                last_reason = str(exc)
                if attempt < self._max_retries:
                    await asyncio.sleep(0.5 * (2**attempt))
                    continue
                raise ExternalServiceError(
                    "Failed to reach Gemini embedding API.",
                    details={"reason": last_reason},
                ) from exc

            if response.status_code < 400:
                body = response.json()
                if not isinstance(body, dict):
                    raise ExternalServiceError("Unexpected Gemini embedding response shape.")
                return body

            last_status = response.status_code
            last_reason = response.text[:250]
            if response.status_code in (429, 500, 502, 503, 504) and attempt < self._max_retries:
                await asyncio.sleep(0.5 * (2**attempt))
                continue
            break

        raise ExternalServiceError(
            "Gemini embedding request failed.",
            details={"status_code": last_status, "reason": last_reason},
        )

    async def embed_query(self, text: str) -> list[float]:
        """Generate a retrieval query embedding vector."""
        cleaned = text.strip()
        if not cleaned:
            raise ExternalServiceError("Query text for embedding cannot be empty.")

        url = f"{GEMINI_API_BASE}/models/{self.model}:embedContent"
        payload: dict[str, Any] = {
            "model": f"models/{self.model}",
            "content": {"parts": [{"text": cleaned}]},
            "taskType": "RETRIEVAL_QUERY",
            "outputDimensionality": self.dimensions,
        }
        body = await self._post_with_retry(url, payload)
        embedding_obj = body.get("embedding")
        values = embedding_obj.get("values") if isinstance(embedding_obj, dict) else None
        if not isinstance(values, list) or not values:
            raise ExternalServiceError("Gemini embedContent returned no embedding values.")
        return _l2_normalize([float(v) for v in values])

    async def embed_documents(
        self,
        texts: list[str],
        *,
        titles: list[str | None] | None = None,
        batch_size: int = 32,
    ) -> list[list[float]]:
        """Embed a list of document chunks in batches using ``batchEmbedContents``."""
        if not texts:
            return []

        url = f"{GEMINI_API_BASE}/models/{self.model}:batchEmbedContents"
        all_vectors: list[list[float]] = []

        for start in range(0, len(texts), batch_size):
            batch_texts = texts[start : start + batch_size]
            requests_payload: list[dict[str, Any]] = []
            for offset_idx, chunk_text in enumerate(batch_texts):
                req_item: dict[str, Any] = {
                    "model": f"models/{self.model}",
                    "content": {"parts": [{"text": chunk_text}]},
                    "taskType": "RETRIEVAL_DOCUMENT",
                    "outputDimensionality": self.dimensions,
                }
                if titles is not None:
                    title_val = titles[start + offset_idx]
                    if title_val:
                        req_item["title"] = title_val[:200]
                requests_payload.append(req_item)

            body = await self._post_with_retry(url, {"requests": requests_payload})
            embeddings_list = body.get("embeddings")
            if not isinstance(embeddings_list, list) or len(embeddings_list) != len(batch_texts):
                raise ExternalServiceError(
                    "Gemini batchEmbedContents returned unexpected embedding count."
                )
            for item in embeddings_list:
                values = item.get("values") if isinstance(item, dict) else None
                if not isinstance(values, list) or not values:
                    raise ExternalServiceError("Gemini batch item missing embedding values.")
                all_vectors.append(_l2_normalize([float(v) for v in values]))

        return all_vectors
