"""Command-line interface for running, managing, and inspecting the Financial Tracker."""

import utils.transport
import utils.session
import argparse
import asyncio
import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Sequence
from urllib.parse import urlsplit, urlunsplit

import uvicorn
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig

from app.core.config import settings
from app.core.logging import setup_logging
from app.db.session import check_db_connection, dispose_engine
from app.services.ingestion.gmail_sync_worker import run_worker_with_engine_cleanup
from app.services.ingestion.worker_health_server import run_worker_service

logger = logging.getLogger("app.cli")


def _parse_windows_listening_pids(output: str, port: int) -> set[int]:
    """Extract PIDs listening on ``port`` from ``netstat -ano`` output."""
    target_port = str(port)
    ignored_pids = {0, os.getpid(), os.getppid()}
    pids: set[int] = set()

    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        proto, local_addr, _, state, pid_str = parts[:5]
        if proto.upper() != "TCP" or state.upper() != "LISTENING":
            continue
        _, _, addr_port = local_addr.rpartition(":")
        if addr_port != target_port:
            continue
        try:
            pid = int(pid_str)
        except ValueError:
            continue
        if pid > 0 and pid not in ignored_pids:
            pids.add(pid)

    return pids


def _find_listening_pids(port: int) -> set[int]:
    """Return PIDs of processes currently listening on ``port``."""
    if sys.platform == "win32":
        result = subprocess.run(
            ["netstat", "-ano"],
            capture_output=True,
            text=True,
            check=False,
        )
        return _parse_windows_listening_pids(result.stdout, port)

    result = subprocess.run(
        ["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"],
        capture_output=True,
        text=True,
        check=False,
    )
    ignored_pids = {0, os.getpid(), os.getppid()}
    pids: set[int] = set()
    for line in result.stdout.splitlines():
        try:
            pid = int(line.strip())
        except ValueError:
            continue
        if pid > 0 and pid not in ignored_pids:
            pids.add(pid)
    return pids


def _terminate_pid(pid: int) -> None:
    """Terminate a process (and its children on Windows)."""
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            text=True,
            check=False,
        )
        return

    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return


def free_port(port: int, *, timeout_s: float = 2.0) -> list[int]:
    """Terminate any process currently listening on ``port`` before starting the server."""
    initial_pids = _find_listening_pids(port)
    if not initial_pids:
        return []

    killed: list[int] = []
    for pid in sorted(initial_pids):
        logger.warning("Port %d is in use by PID %d; terminating existing process.", port, pid)
        _terminate_pid(pid)
        killed.append(pid)

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        remaining = _find_listening_pids(port)
        if not remaining:
            break
        if sys.platform != "win32":
            for pid in remaining:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        time.sleep(0.05)

    return killed


def _mask_database_url(url: str) -> str:
    """Mask the password portion of a database URL for safe terminal display."""
    parsed = urlsplit(url)
    if parsed.password is None:
        return url
    user = parsed.username or ""
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    netloc = f"{user}:***@{host}{port}"
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def _run_uvicorn(*, host: str, port: int, reload: bool) -> int:
    """Free the target port if occupied, then start the uvicorn ASGI server."""
    free_port(port)
    uvicorn.run(
        "app.main:app",
        host=host,
        port=port,
        reload=reload,
        reload_dirs=["app"] if reload else None,
        log_config=None,
    )
    return 0


def _handle_serve(args: argparse.Namespace) -> int:
    return _run_uvicorn(host=args.host, port=args.port, reload=args.reload)


def _handle_db_check(_args: argparse.Namespace) -> int:
    async def _run() -> None:
        try:
            await check_db_connection()
        finally:
            await dispose_engine()

    asyncio.run(_run())
    print("Database connection OK.")
    return 0


def _handle_db_migrate(args: argparse.Namespace) -> int:
    cfg = AlembicConfig("alembic.ini")
    alembic_command.upgrade(cfg, args.revision)
    return 0


def _handle_db_current(_args: argparse.Namespace) -> int:
    cfg = AlembicConfig("alembic.ini")
    alembic_command.current(cfg)
    return 0


def _handle_worker(args: argparse.Namespace) -> int:
    if args.health_server:
        asyncio.run(
            run_worker_service(
                poll_interval=args.poll_interval,
                host=args.health_host,
                port=args.health_port,
            )
        )
    else:
        asyncio.run(
            run_worker_with_engine_cleanup(
                poll_interval=args.poll_interval,
                once=args.once,
            )
        )
    return 0


def _handle_config_show(_args: argparse.Namespace) -> int:
    rows = [
        ("app_name", settings.APP_NAME),
        ("app_env", settings.APP_ENV),
        ("debug", str(settings.DEBUG)),
        ("api_v1_prefix", settings.API_V1_PREFIX),
        ("database_url", _mask_database_url(settings.async_database_url)),
        ("llm_model", settings.LLM_MODEL),
        ("groq_api_key", "set" if settings.GROQ_API_KEY else "unset"),
        ("embedding_model", settings.EMBEDDING_MODEL),
        ("gemini_api_key", "set" if settings.GEMINI_API_KEY else "unset"),
        ("timezone", settings.DEFAULT_TIMEZONE),
        ("currency", settings.DEFAULT_CURRENCY),
    ]
    for key, value in rows:
        print(f"{key}: {value}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build and return the root CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="finance",
        description="Financial Tracker API management CLI.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # serve
    serve_parser = subparsers.add_parser("serve", help="Run the FastAPI development server.")
    serve_parser.add_argument("--host", default=settings.HOST, help="Bind host.")
    serve_parser.add_argument("--port", type=int, default=settings.PORT, help="Bind port.")
    serve_parser.add_argument("--reload", action="store_true", help="Enable auto-reload.")
    serve_parser.set_defaults(handler=_handle_serve)

    # worker
    worker_parser = subparsers.add_parser(
        "worker",
        help="Run the PostgreSQL-backed Gmail sync worker.",
    )
    worker_parser.add_argument(
        "--poll-interval",
        type=float,
        default=2.0,
        help="Seconds to wait when no queued job is available.",
    )
    worker_parser.add_argument(
        "--once",
        action="store_true",
        help="Process at most one available job and exit.",
    )
    worker_parser.add_argument(
        "--health-server",
        action="store_true",
        help="Serve an HTTP health endpoint alongside the worker loop.",
    )
    worker_parser.add_argument(
        "--health-host",
        default="0.0.0.0",
        help="Host for the optional worker health server.",
    )
    worker_parser.add_argument(
        "--health-port",
        type=int,
        default=None,
        help="Port for the optional worker health server.",
    )
    worker_parser.set_defaults(handler=_handle_worker)

    # db
    db_parser = subparsers.add_parser("db", help="Database and Alembic migration commands.")
    db_subparsers = db_parser.add_subparsers(dest="db_command", required=True)

    db_check_parser = db_subparsers.add_parser("check", help="Check PostgreSQL connectivity.")
    db_check_parser.set_defaults(handler=_handle_db_check)

    db_migrate_parser = db_subparsers.add_parser("migrate", help="Run Alembic migrations.")
    db_migrate_parser.add_argument(
        "--revision",
        default="head",
        help="Target Alembic revision (default: head).",
    )
    db_migrate_parser.set_defaults(handler=_handle_db_migrate)

    db_current_parser = db_subparsers.add_parser("current", help="Show current Alembic revision.")
    db_current_parser.set_defaults(handler=_handle_db_current)

    # config
    config_parser = subparsers.add_parser("config", help="Inspect application configuration.")
    config_subparsers = config_parser.add_subparsers(dest="config_command", required=True)

    config_show_parser = config_subparsers.add_parser(
        "show",
        help="Print sanitized configuration values.",
    )
    config_show_parser.set_defaults(handler=_handle_config_show)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    setup_logging()
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = args.handler
    result: int = handler(args)
    return result


def run_dev(argv: Sequence[str] | None = None) -> int:
    """Shortcut entrypoint for ``uv run dev`` to start the auto-reloading server."""
    setup_logging()
    parser = argparse.ArgumentParser(
        prog="dev",
        description="Run the Financial Tracker FastAPI development server with auto-reload.",
    )
    parser.add_argument("--host", default=settings.HOST, help="Bind host.")
    parser.add_argument("--port", type=int, default=settings.PORT, help="Bind port.")
    args = parser.parse_args(argv)
    return _run_uvicorn(host=args.host, port=args.port, reload=True)


if __name__ == "__main__":
    sys.exit(main())
