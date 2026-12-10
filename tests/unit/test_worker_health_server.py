"""Tests for the worker's lightweight HTTP health endpoint."""

import asyncio

import pytest

from app.services.ingestion.worker_health_server import _handle_health_request


@pytest.mark.unit
@pytest.mark.parametrize(
    ("path", "expected_status", "expected_body"),
    [
        ("/health", b"200 OK", b"ok\n"),
        ("/unknown", b"404 Not Found", b"Not Found\n"),
    ],
)
async def test_worker_health_endpoint(
    path: str,
    expected_status: bytes,
    expected_body: bytes,
) -> None:
    """Return liveness for /health and 404 for unrelated paths."""
    server = await asyncio.start_server(_handle_health_request, "127.0.0.1", 0)
    async with server:
        address = server.sockets[0].getsockname()
        reader, writer = await asyncio.open_connection("127.0.0.1", address[1])
        writer.write(f"GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode("ascii"))
        await writer.drain()
        response = await reader.read()
        writer.close()
        await writer.wait_closed()

    assert expected_status in response
    assert response.endswith(expected_body)
