"""API tests for root redirect, health endpoints, and request middleware."""

import pytest
from httpx import AsyncClient


@pytest.mark.api
async def test_root_redirects_to_docs(async_client: AsyncClient) -> None:
    """Verify root URL redirects to interactive Swagger docs."""
    response = await async_client.get("/", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "/docs"
    assert "x-request-id" in response.headers

    docs_response = await async_client.get("/", follow_redirects=True)
    assert docs_response.status_code == 200
    assert "Swagger UI" in docs_response.text


@pytest.mark.api
async def test_health_check(async_client: AsyncClient) -> None:
    """Verify v1 health endpoint returns service metadata."""
    response = await async_client.get("/api/v1/health")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["service"] == "Financial Tracker API"
    assert payload["version"] == "0.1.0"
    assert "x-request-id" in response.headers


@pytest.mark.api
async def test_unknown_route_returns_structured_error(async_client: AsyncClient) -> None:
    """Verify HTTP errors use the global structured JSON error envelope."""
    response = await async_client.get("/api/v1/does-not-exist")
    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "http_404"
    assert body["error"]["request_id"]
