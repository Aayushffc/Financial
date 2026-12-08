"""CLI entrypoint for running the FinSight MCP server (`python -m app.modules.mcp`)."""

import argparse
from typing import Literal, cast

from app.modules.mcp.server import create_finsight_mcp_server


def main() -> None:
    """Launch the FinSight AI read-only MCP server over stdio or streamable HTTP."""
    parser = argparse.ArgumentParser(description="Run FinSight AI MCP Server")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="MCP transport protocol (default: stdio)",
    )
    parser.add_argument(
        "--user-email",
        default=None,
        help="Optional user email scope (defaults to DEV_USER_EMAIL)",
    )
    args = parser.parse_args()
    server = create_finsight_mcp_server(user_email=args.user_email)
    transport = cast(Literal["stdio", "streamable-http"], args.transport)
    server.run(transport=transport)


if __name__ == "__main__":
    main()
