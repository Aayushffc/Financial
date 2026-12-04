"""Unit tests for domain exception handlers."""

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.exceptions import NotFoundError, register_exception_handlers


@pytest.mark.unit
async def test_app_error_handler_formats_response() -> None:
    """Verify custom AppError subclasses serialize into structured JSON payloads."""
    test_app = FastAPI()
    register_exception_handlers(test_app)

    @test_app.get("/missing")
    async def missing_route() -> None:
        raise NotFoundError("Card not found", details={"card_id": "123"})

    async with AsyncClient(
        transport=ASGITransport(app=test_app),
        base_url="http://test",
    ) as client:
        response = await client.get("/missing")

    assert response.status_code == 404
    assert response.json() == {
        "error": {
            "code": "not_found",
            "message": "Card not found",
            "details": {"card_id": "123"},
            "request_id": None,
        }
    }
