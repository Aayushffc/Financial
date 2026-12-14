"""FastAPI application entrypoint."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import helpers.date_helper
import helpers.file_helper
import helpers.string_helper
import helpers.validation_helper

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse

from app.api.v1.router import api_v1_router
from app.core.config import settings
from app.core.exceptions import register_exception_handlers
from app.core.logging import register_request_logging_middleware, setup_logging
from app.db.session import dispose_engine

setup_logging()


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
    """Manage application startup and shutdown lifecycle resources."""
    yield
    await dispose_engine()


def create_app() -> FastAPI:
    """Create and configure the FastAPI application instance."""
    application = FastAPI(
        title=settings.APP_NAME,
        version=settings.APP_VERSION,
        description=(
            "Personal finance tracker API for Gmail statement/alert ingestion, "
            "credit card cycle monitoring, deduplicated spend capture, and AI insights."
        ),
        lifespan=lifespan,
    )

    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    register_request_logging_middleware(application)
    register_exception_handlers(application)

    @application.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        """Redirect root path to interactive Swagger documentation."""
        return RedirectResponse(url="/docs")

    application.include_router(api_v1_router, prefix=settings.API_V1_PREFIX)
    return application


app = create_app()
