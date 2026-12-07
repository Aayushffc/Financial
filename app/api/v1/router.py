"""Version 1 API router aggregating all domain endpoint routers."""

from fastapi import APIRouter

from app.api.v1.endpoints.health import router as health_router
from app.api.v1.endpoints.integrations import router as integrations_router

api_v1_router = APIRouter()
api_v1_router.include_router(health_router, tags=["health"])
api_v1_router.include_router(
    integrations_router,
    prefix="/integrations",
    tags=["integrations"],
)
