"""Health check endpoints for service and PostgreSQL readiness."""

from fastapi import APIRouter

from app.core.config import settings
from app.core.exceptions import DatabaseError
from app.db.session import check_db_connection

router = APIRouter()


@router.get("/health", summary="Service liveness check")
async def health_check() -> dict[str, str]:
    """Return service liveness status."""
    return {
        "status": "ok",
        "service": settings.APP_NAME,
        "version": settings.APP_VERSION,
    }


@router.get("/health/db", summary="Database connectivity check")
async def database_health_check() -> dict[str, str]:
    """Verify PostgreSQL connectivity via a lightweight query."""
    try:
        await check_db_connection()
    except Exception as exc:
        raise DatabaseError("Database connection check failed.") from exc

    return {"status": "ok", "database": "connected"}
