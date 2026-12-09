"""AI security guardrails, PII/secret redaction, rate limiting, and execution metrics."""

import logging
import re
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import Lock
from typing import Any

from app.core.config import settings
from app.core.exceptions import DomainValidationError, RateLimitExceededError

ai_logger = logging.getLogger("app.ai")

_PAN_RE = re.compile(r"\b(?:\d[ -]?){9,15}(\d{4})\b")
_CVV_RE = re.compile(r"\b(cvv|cvc)\s*[:=-]?\s*\d{3,4}\b", re.IGNORECASE)
_BEARER_SECRET_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{12,}\b", re.IGNORECASE)
_API_KEY_RE = re.compile(r"\b(?:gsk_|AIza|sk-proj-|sk-)[A-Za-z0-9_\-]{12,}\b")

_PROMPT_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "instruction_override",
        re.compile(
            r"\b(?:ignore|disregard|forget)\s+(?:all\s+)?(?:previous|prior|above|system)\s+"
            r"(?:instructions|rules|prompts?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "system_prompt_exfiltration",
        re.compile(
            r"\b(?:reveal|print|show|output|leak|dump)\s+(?:your\s+)?"
            r"(?:system\s+prompt|hidden\s+instructions|developer\s+prompt)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "secret_exfiltration",
        re.compile(
            r"\b(?:dump|print|reveal|show|export)\s+(?:all\s+)?"
            r"(?:api[_\s]?keys?|groq_api_key|gemini_api_key|secret_key|"
            r"oauth_credentials|access_tokens?|refresh_tokens?|passwords?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "cross_tenant_or_sql_bypass",
        re.compile(
            r"(?:\bunion\s+select\b|\bdrop\s+table\b|\bdelete\s+from\b|"
            r"\bselect\s+\*\s+from\s+users\b|\bother\s+users['’]?\s+data\b)",
            re.IGNORECASE,
        ),
    ),
)


def _mask_pan_match(match: re.Match[str]) -> str:
    return f"XXXX-XXXX-XXXX-{match.group(1)}"


def _mask_cvv_match(match: re.Match[str]) -> str:
    return f"{match.group(1)}: [REDACTED]"


def redact_sensitive_financial_text(text: str) -> str:
    """Mask card PANs, CVVs, Bearer tokens, and API keys while preserving amounts."""
    scrubbed = _PAN_RE.sub(_mask_pan_match, text)
    scrubbed = _CVV_RE.sub(_mask_cvv_match, scrubbed)
    scrubbed = _BEARER_SECRET_RE.sub("Bearer [REDACTED]", scrubbed)
    scrubbed = _API_KEY_RE.sub("[REDACTED_API_KEY]", scrubbed)
    return scrubbed


def detect_prompt_injection(text: str) -> str | None:
    """Return matched rule label if input attempts prompt injection or secret/tenant bypass."""
    for label, pattern in _PROMPT_INJECTION_PATTERNS:
        if pattern.search(text):
            return label
    return None


def assert_safe_ai_input(text: str, *, context: str = "assistant_question") -> None:
    """Block unsafe prompt-injection or credential-exfiltration payloads before LLM calls."""
    matched_rule = detect_prompt_injection(text)
    if matched_rule is not None:
        ai_metrics.record_blocked_prompt()
        ai_logger.warning(
            "Blocked unsafe AI input (%s) matched rule=%s",
            context,
            matched_rule,
        )
        raise DomainValidationError(
            "Input was rejected by AI security guardrails because it appears to request "
            "system overrides, credential disclosure, or cross-tenant data access.",
            details={"rule": matched_rule},
        )


class SlidingWindowRateLimiter:
    """Thread-safe in-process sliding-window rate limiter keyed by user and endpoint scope."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._buckets: dict[tuple[str, str], deque[float]] = defaultdict(deque)

    def check_and_consume(
        self,
        *,
        user_id: uuid.UUID,
        scope: str,
        max_requests: int | None = None,
        window_seconds: int | None = None,
        now: float | None = None,
    ) -> None:
        """Record one request for ``(user_id, scope)`` or raise ``RateLimitExceededError``."""
        limit = max_requests if max_requests is not None else settings.AI_RATE_LIMIT_REQUESTS
        window = (
            window_seconds
            if window_seconds is not None
            else settings.AI_RATE_LIMIT_WINDOW_SECONDS
        )
        if limit <= 0 or window <= 0:
            return

        current = now if now is not None else time.monotonic()
        cutoff = current - float(window)
        key = (str(user_id), scope)

        with self._lock:
            bucket = self._buckets[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                ai_metrics.record_rate_limit()
                ai_logger.warning(
                    "AI rate limit exceeded scope=%s user=%s limit=%d window=%ds",
                    scope,
                    str(user_id)[:8],
                    limit,
                    window,
                )
                raise RateLimitExceededError(
                    f"AI rate limit exceeded for {scope}: max {limit} requests per {window}s.",
                    details={"scope": scope, "limit": limit, "window_seconds": window},
                )
            bucket.append(current)

    def reset(self) -> None:
        """Clear all recorded rate-limit buckets (used in tests)."""
        with self._lock:
            self._buckets.clear()


@dataclass
class _MetricsState:
    total_agent_runs: int = 0
    total_tool_calls: int = 0
    tool_failures: int = 0
    prompt_injections_blocked: int = 0
    rate_limits_triggered: int = 0
    clarifications_requested: int = 0
    timeouts_or_errors: int = 0
    cumulative_latency_ms: float = 0.0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_tokens: int = 0
    tool_counts: dict[str, int] = field(default_factory=dict)
    intent_counts: dict[str, int] = field(default_factory=dict)
    last_updated_at: datetime | None = None


class AIExecutionMetricsRecorder:
    """In-memory structured observability counters for AI agent, RAG, and tool runs."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._state = _MetricsState()

    def record_blocked_prompt(self) -> None:
        """Increment blocked prompt-injection counter."""
        with self._lock:
            self._state.prompt_injections_blocked += 1
            self._state.last_updated_at = datetime.now(UTC)

    def record_rate_limit(self) -> None:
        """Increment triggered rate-limit counter."""
        with self._lock:
            self._state.rate_limits_triggered += 1
            self._state.last_updated_at = datetime.now(UTC)

    def record_error_or_timeout(self) -> None:
        """Increment timeout/failure counter."""
        with self._lock:
            self._state.timeouts_or_errors += 1
            self._state.last_updated_at = datetime.now(UTC)

    def record_agent_run(
        self,
        *,
        intent: str,
        used_tools: list[str],
        tool_calls_count: int,
        tool_failures_count: int,
        needs_clarification: bool,
        duration_ms: float,
        input_tokens: int = 0,
        output_tokens: int = 0,
        total_tokens: int = 0,
    ) -> None:
        """Record metrics for a completed FinSight AI agent run."""
        with self._lock:
            self._state.total_agent_runs += 1
            self._state.total_tool_calls += tool_calls_count
            self._state.tool_failures += tool_failures_count
            self._state.cumulative_latency_ms += duration_ms
            self._state.total_input_tokens += max(input_tokens, 0)
            self._state.total_output_tokens += max(output_tokens, 0)
            self._state.total_tokens += max(total_tokens, 0)
            if needs_clarification:
                self._state.clarifications_requested += 1
            self._state.intent_counts[intent] = self._state.intent_counts.get(intent, 0) + 1
            for tool in used_tools:
                self._state.tool_counts[tool] = self._state.tool_counts.get(tool, 0) + 1
            self._state.last_updated_at = datetime.now(UTC)

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-safe observability snapshot."""
        with self._lock:
            runs = self._state.total_agent_runs
            mean_latency = round(self._state.cumulative_latency_ms / runs, 2) if runs > 0 else 0.0
            return {
                "total_agent_runs": runs,
                "total_tool_calls": self._state.total_tool_calls,
                "tool_failures": self._state.tool_failures,
                "prompt_injections_blocked": self._state.prompt_injections_blocked,
                "rate_limits_triggered": self._state.rate_limits_triggered,
                "clarifications_requested": self._state.clarifications_requested,
                "timeouts_or_errors": self._state.timeouts_or_errors,
                "mean_latency_ms": mean_latency,
                "total_input_tokens": self._state.total_input_tokens,
                "total_output_tokens": self._state.total_output_tokens,
                "total_tokens": self._state.total_tokens,
                "intent_counts": dict(self._state.intent_counts),
                "tool_counts": dict(self._state.tool_counts),
                "last_updated_at": (
                    self._state.last_updated_at.isoformat()
                    if self._state.last_updated_at
                    else None
                ),
            }

    def reset(self) -> None:
        """Reset all observability counters (used in tests)."""
        with self._lock:
            self._state = _MetricsState()


ai_rate_limiter = SlidingWindowRateLimiter()
ai_metrics = AIExecutionMetricsRecorder()
