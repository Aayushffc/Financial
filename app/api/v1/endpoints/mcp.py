"""API inspection endpoint exposing the FinSight MCP Server manifest."""

from typing import Any

from fastapi import APIRouter

from app.api.dependencies import CurrentUser
from app.modules.mcp.server import create_finsight_mcp_server, describe_mcp_capabilities

router = APIRouter()


@router.get(
    "/manifest",
    summary="Inspect tools, resources, and prompts registered on the FinSight MCP server",
)
async def get_mcp_manifest(current_user: CurrentUser) -> dict[str, Any]:
    """Return the read-only MCP capabilities exposed for the authenticated user."""
    server = create_finsight_mcp_server(user_email=current_user.email)
    return await describe_mcp_capabilities(server)
