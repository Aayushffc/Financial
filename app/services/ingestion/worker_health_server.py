"""HTTP health server for running the background worker as a Render web service."""

import asyncio
import logging
import os

from app.core.config import settings
from app.db.session import dispose_engine
from app.services.ingestion.gmail_sync_worker import run_worker

logger = logging.getLogger("app.ingestion.worker")


async def _handle_health_request(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    request_line = await reader.readline()
    try:
        request = request_line.decode("ascii").strip().split(" ", 2)
    except UnicodeDecodeError:
        request = []

    while request and await reader.readline() not in {b"\r\n", b"\n", b""}:
        pass

    if len(request) != 3:
        status, reason, body = 400, "Bad Request", b"Bad Request\n"
    elif request[0] == "GET" and request[1] == "/health":
        status, reason, body = 200, "OK", b"ok\n"
    else:
        status, reason, body = 404, "Not Found", b"Not Found\n"

    response = (
        f"HTTP/1.1 {status} {reason}\r\n"
        "Content-Type: text/plain\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii") + body
    writer.write(response)
    try:
        await writer.drain()
    except ConnectionError:
        pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except ConnectionError:
            pass


async def run_worker_service(
    *,
    poll_interval: float = 2.0,
    host: str = "0.0.0.0",
    port: int | None = None,
) -> None:
    """Run the worker loop with an HTTP endpoint for Render health checks."""
    if port is None:
        port = int(os.environ.get("PORT", settings.PORT))

    server = await asyncio.start_server(_handle_health_request, host, port)
    logger.info("Worker health server listening on %s:%d", host, port)
    worker_task = asyncio.create_task(run_worker(poll_interval=poll_interval))
    server_task = asyncio.create_task(server.serve_forever())

    try:
        completed, _ = await asyncio.wait(
            {worker_task, server_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in completed:
            task.result()
    finally:
        server.close()
        await server.wait_closed()
        for task in (worker_task, server_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(worker_task, server_task, return_exceptions=True)
        await dispose_engine()
