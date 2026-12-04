"""Structured colored logging and HTTP request observability middleware."""

import logging
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar

from fastapi import FastAPI, Request, Response

from app.core.config import settings

# ANSI colors for terminal output
COLORS: dict[str, str] = {
    "DEBUG": "\033[36m",     # Cyan
    "INFO": "\033[32m",      # Green
    "WARNING": "\033[33m",   # Yellow
    "ERROR": "\033[31m",     # Red
    "CRITICAL": "\033[35m",  # Magenta
}
RESET = "\033[0m"

request_id_ctx: ContextVar[str | None] = ContextVar("request_id", default=None)


class RequestIdFilter(logging.Filter):
    """Attach the active ``request_id`` context value to every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_ctx.get() or "-"
        return True


class ColoredFormatter(logging.Formatter):
    """Formatter that adds ANSI colors to log level names for terminal output."""

    def __init__(self, fmt: str, datefmt: str | None = None, *, use_color: bool = True) -> None:
        super().__init__(fmt=fmt, datefmt=datefmt)
        self.use_color = use_color

    def format(self, record: logging.LogRecord) -> str:
        original_levelname = record.levelname
        if self.use_color and original_levelname in COLORS:
            color = COLORS[original_levelname]
            record.levelname = f"{color}{original_levelname:<8}{RESET}"
        else:
            record.levelname = f"{original_levelname:<8}"

        try:
            return super().format(record)
        finally:
            record.levelname = original_levelname


def setup_logging(level: str | None = None, *, use_color: bool | None = None) -> None:
    """Configure application-wide root logging with ANSI colors and request IDs."""
    log_level_name = (level or settings.LOG_LEVEL).upper()
    log_level = getattr(logging, log_level_name, logging.INFO)

    if use_color is None:
        use_color = sys.stdout.isatty() or settings.APP_ENV == "development"

    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(RequestIdFilter())
    handler.setFormatter(
        ColoredFormatter(
            fmt="%(asctime)s | %(levelname)s | %(request_id)s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
            use_color=use_color,
        )
    )

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.setLevel(log_level)
    root_logger.addHandler(handler)

    # Keep third-party loggers aligned without duplicate uvicorn access noise.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def register_request_logging_middleware(app: FastAPI) -> None:
    """Register per-request logging and ``X-Request-ID`` correlation middleware."""
    logger = logging.getLogger("app.http")

    @app.middleware("http")
    async def request_logging_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
        token = request_id_ctx.set(request_id)
        request.state.request_id = request_id

        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            duration_ms = (time.perf_counter() - start) * 1000
            logger.exception(
                "%s %s -> 500 (%.2f ms)",
                request.method,
                request.url.path,
                duration_ms,
            )
            raise
        else:
            duration_ms = (time.perf_counter() - start) * 1000
            status_code = response.status_code
            log_fn = (
                logger.error
                if status_code >= 500
                else logger.warning
                if status_code >= 400
                else logger.info
            )
            log_fn(
                "%s %s -> %d (%.2f ms)",
                request.method,
                request.url.path,
                status_code,
                duration_ms,
            )
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            request_id_ctx.reset(token)
