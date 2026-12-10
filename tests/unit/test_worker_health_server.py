"""Tests for the worker's lightweight HTTP health endpoint."""

import asyncio
import socket
from unittest.mock import AsyncMock

import pytest

import app.services.ingestion.worker_health_server as worker_health_server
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


@pytest.mark.unit
async def test_worker_health_server_uses_render_port_while_worker_keeps_polling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bind on Render's PORT and serve health requests without pausing worker polling."""
    with socket.socket() as available_port:
        available_port.bind(("0.0.0.0", 0))
        port = available_port.getsockname()[1]

    monkeypatch.setenv("PORT", str(port))
    dispose_engine = AsyncMock()
    monkeypatch.setattr(worker_health_server, "dispose_engine", dispose_engine)
    poll_count = 0

    async def poll_worker(*, poll_interval: float) -> None:
        nonlocal poll_count
        while True:
            poll_count += 1
            await asyncio.sleep(poll_interval)

    monkeypatch.setattr(worker_health_server, "run_worker", poll_worker)
    service_task = asyncio.create_task(
        worker_health_server.run_worker_service(poll_interval=0.01)
    )

    try:
        async with asyncio.timeout(2):
            while poll_count < 2:
                await asyncio.sleep(0.01)

        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n")
        await writer.drain()
        response = await asyncio.wait_for(reader.read(), timeout=1)
        writer.close()
        await writer.wait_closed()

        assert b"200 OK" in response
        previous_poll_count = poll_count
        await asyncio.sleep(0.03)
        assert poll_count > previous_poll_count
        assert not service_task.done()
    finally:
        service_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await service_task

    dispose_engine.assert_awaited_once()
