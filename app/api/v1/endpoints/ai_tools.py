"""API endpoints exposing the read-only Financial AI Tool Layer catalog and execution."""

from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.dependencies import CurrentUser, DbSession
from app.core.ai_security import ai_rate_limiter
from app.modules.ai_tools.registry import FinancialToolRegistry
from app.modules.ai_tools.schemas import (
    ToolCatalogResponse,
    ToolInvocationResult,
    ToolInvokeRequest,
)

router = APIRouter()


def get_tool_registry() -> FinancialToolRegistry:
    """Provide a FinancialToolRegistry containing all read-only financial and RAG tools."""
    return FinancialToolRegistry()


ToolRegistryDep = Annotated[FinancialToolRegistry, Depends(get_tool_registry)]


@router.get(
    "",
    response_model=ToolCatalogResponse,
    summary="List registered read-only Financial AI tools and JSON schemas",
)
async def list_ai_tools(
    current_user: CurrentUser,
    registry: ToolRegistryDep,
) -> ToolCatalogResponse:
    """Return catalog metadata and input schemas for AI financial tools."""
    _ = current_user
    return registry.list_definitions()


@router.post(
    "/invoke",
    response_model=ToolInvocationResult,
    summary="Invoke a read-only Financial AI tool scoped strictly to the authenticated user",
)
async def invoke_ai_tool(
    payload: ToolInvokeRequest,
    current_user: CurrentUser,
    session: DbSession,
    registry: ToolRegistryDep,
) -> ToolInvocationResult:
    """Validate tool arguments and run the requested tool under strict tenant isolation."""
    ai_rate_limiter.check_and_consume(user_id=current_user.id, scope="ai_tools")
    return await registry.invoke(
        user=current_user,
        session=session,
        tool_name=payload.tool_name,
        arguments=payload.arguments,
    )
