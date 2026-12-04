"""Version 1 API router aggregating all domain endpoint routers."""

from fastapi import APIRouter

from app.api.v1.endpoints.health import router as health_router

api_v1_router = APIRouter()
api_v1_router.include_router(health_router, tags=["health"])
