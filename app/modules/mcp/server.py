"""Model Context Protocol (MCP) server exposing read-only FinSight financial capabilities."""

import json
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import UnauthorizedError
from app.db.session import async_session_factory
from app.models.user import User
from app.modules.ai_tools.registry import FinancialToolRegistry
from app.repositories.user_repository import UserRepository

SessionContextFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]

_READ_ONLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)


async def _resolve_mcp_user(
    session: AsyncSession,
    *,
    user_email: str | None,
) -> User:
    """Resolve and validate the active FinSight tenant for an MCP session."""
    repo = UserRepository(session)
    if user_email is not None:
        user = await repo.get_by_email(user_email.strip().lower())
        if user is None or not user.is_active:
            raise UnauthorizedError("Configured MCP user does not exist or is inactive.")
        return user

    user, created = await repo.get_or_create_dev_user(
        email=settings.DEV_USER_EMAIL,
        full_name=settings.DEV_USER_NAME,
        default_currency=settings.DEFAULT_CURRENCY,
        timezone=settings.DEFAULT_TIMEZONE,
    )
    if created:
        await session.commit()
        await session.refresh(user)
    if not user.is_active:
        raise UnauthorizedError("Configured default user account is inactive.")
    return user


def create_finsight_mcp_server(
    *,
    user_email: str | None = None,
    session_factory: SessionContextFactory | None = None,
    registry: FinancialToolRegistry | None = None,
) -> MCPServer:
    """Create a configured ``MCPServer`` exposing Batch 4 read-only financial & RAG tools."""
    active_factory: SessionContextFactory = session_factory or async_session_factory
    active_registry = registry or FinancialToolRegistry()

    mcp = MCPServer(
        name="FinSight AI Financial MCP",
        instructions=(
            "Read-only personal finance ledger tools backed by PostgreSQL and hybrid RAG "
            "citations over parsed financial documents."
        ),
    )

    async def _run_tool(tool_name: str, raw_args: dict[str, Any]) -> dict[str, Any]:
        cleaned_args = {key: value for key, value in raw_args.items() if value is not None}
        async with active_factory() as session:
            user = await _resolve_mcp_user(session, user_email=user_email)
            result = await active_registry.invoke(
                user=user,
                session=session,
                tool_name=tool_name,
                arguments=cleaned_args,
            )
            return result.model_dump(mode="json")

    @mcp.tool(
        name="get_account_balances",
        description=(
            "Get bank, cash, wallet, and credit card balances plus separated liquid assets, "
            "card liabilities, available credit, and net position."
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def get_account_balances(active_only: bool = True) -> dict[str, Any]:
        return await _run_tool("get_account_balances", {"active_only": active_only})

    @mcp.tool(
        name="get_credit_cards_summary",
        description=(
            "Get credit card credit limits, utilization percentage, active billing cycle "
            "window, net cycle spend, statement date, and payment due date."
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def get_credit_cards_summary(
        card_id: str | None = None,
        active_only: bool = True,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        return await _run_tool(
            "get_credit_cards_summary",
            {"card_id": card_id, "active_only": active_only, "as_of": as_of},
        )

    @mcp.tool(
        name="get_spending_summary",
        description=(
            "Compute authoritative SQL spending totals (gross expenses, refunds, net spend, "
            "income) grouped by currency, category, and top merchants."
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def get_spending_summary(
        start_at: str | None = None,
        end_at: str | None = None,
        category: str | None = None,
        merchant_query: str | None = None,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        return await _run_tool(
            "get_spending_summary",
            {
                "start_at": start_at,
                "end_at": end_at,
                "category": category,
                "merchant_query": merchant_query,
                "account_id": account_id,
            },
        )

    @mcp.tool(
        name="compare_spending_periods",
        description=(
            "Compare authoritative SQL spending across two date windows (defaults to last "
            "calendar month vs the month before), returning absolute and percentage deltas."
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def compare_spending_periods(
        current_start: str | None = None,
        current_end: str | None = None,
        previous_start: str | None = None,
        previous_end: str | None = None,
        category: str | None = None,
        merchant_query: str | None = None,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        return await _run_tool(
            "compare_spending_periods",
            {
                "current_start": current_start,
                "current_end": current_end,
                "previous_start": previous_start,
                "previous_end": previous_end,
                "category": category,
                "merchant_query": merchant_query,
                "account_id": account_id,
            },
        )

    @mcp.tool(
        name="search_transactions",
        description=(
            "Search canonical ledger transactions filtered by merchant, category, kind, "
            "direction, amount bounds, and date window."
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def search_transactions(
        merchant_query: str | None = None,
        category: str | None = None,
        kind: str | None = None,
        direction: str | None = None,
        start_at: str | None = None,
        end_at: str | None = None,
        min_amount: float | None = None,
        max_amount: float | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        return await _run_tool(
            "search_transactions",
            {
                "merchant_query": merchant_query,
                "category": category,
                "kind": kind,
                "direction": direction,
                "start_at": start_at,
                "end_at": end_at,
                "min_amount": min_amount,
                "max_amount": max_amount,
                "limit": limit,
            },
        )

    @mcp.tool(
        name="get_recurring_and_upcoming",
        description=(
            "List recurring subscriptions, rent, EMIs, salary, and utilities along with "
            "upcoming cashflow projections over the next horizon_days."
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def get_recurring_and_upcoming(
        horizon_days: int = 30,
        pattern_kind: str | None = None,
        active_only: bool = True,
    ) -> dict[str, Any]:
        return await _run_tool(
            "get_recurring_and_upcoming",
            {
                "horizon_days": horizon_days,
                "pattern_kind": pattern_kind,
                "active_only": active_only,
            },
        )

    @mcp.tool(
        name="get_reconciliation_and_review_status",
        description=(
            "Inspect registered statements, balance reconciliation status, and uncertain "
            "transaction matches queued for human review."
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def get_reconciliation_and_review_status(
        statement_id: str | None = None,
        include_review_queue: bool = True,
        limit: int = 20,
    ) -> dict[str, Any]:
        return await _run_tool(
            "get_reconciliation_and_review_status",
            {
                "statement_id": statement_id,
                "include_review_queue": include_review_queue,
                "limit": limit,
            },
        )

    @mcp.tool(
        name="list_merchants_summary",
        description="List normalized canonical merchants and category mappings.",
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def list_merchants_summary(
        search: str | None = None,
        limit: int = 25,
    ) -> dict[str, Any]:
        return await _run_tool(
            "list_merchants_summary",
            {"search": search, "limit": limit},
        )

    @mcp.tool(
        name="search_financial_documents",
        description=(
            "Search unstructured financial documents (statements, invoices, receipts, fee "
            "schedules, bank notices) via hybrid RAG returning provenance citations."
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def search_financial_documents(
        question: str,
        mode: str = "hybrid",
        top_k: int = 5,
        document_types: list[str] | None = None,
        start_at: str | None = None,
        end_at: str | None = None,
    ) -> dict[str, Any]:
        return await _run_tool(
            "search_financial_documents",
            {
                "question": question,
                "mode": mode,
                "top_k": top_k,
                "document_types": document_types,
                "start_at": start_at,
                "end_at": end_at,
            },
        )

    @mcp.resource(
        "finsight://catalog/tools",
        name="financial_tool_catalog",
        title="FinSight Read-Only Financial Tool Catalog",
        description="JSON schema catalog of all read-only financial and RAG MCP tools.",
        mime_type="application/json",
    )
    def read_tool_catalog_resource() -> str:
        return active_registry.list_definitions().model_dump_json(indent=2)

    @mcp.resource(
        "finsight://ledger/balances",
        name="account_balance_summary",
        title="Live Account Balance Summary",
        description="Current separated liquid asset and credit card liability snapshot.",
        mime_type="application/json",
    )
    async def read_balance_summary_resource() -> str:
        payload = await _run_tool("get_account_balances", {"active_only": True})
        return json.dumps(payload, indent=2)

    @mcp.prompt(
        name="monthly_spending_review",
        title="Monthly Spending & Cashflow Review",
        description=(
            "Structured guide to review monthly spend comparisons, cards, and recurring due."
        ),
    )
    def monthly_spending_review_prompt(month_label: str = "last month") -> str:
        return (
            f"Analyze my finances for {month_label} using FinSight MCP tools:\n"
            "1. Call `compare_spending_periods` to compare spend vs the prior month.\n"
            "2. Call `get_credit_cards_summary` to inspect card utilization and due dates.\n"
            "3. Call `get_recurring_and_upcoming` for the next 30 days of expected bills/salary.\n"
            "Summarize key figures per currency and highlight notable changes."
        )

    @mcp.prompt(
        name="statement_fee_audit",
        title="Statement Fee & Ledger Cross-Check",
        description="Cross-check document fee explanations against recorded ledger charges.",
    )
    def statement_fee_audit_prompt(topic: str = "annual maintenance fees") -> str:
        return (
            f"Audit {topic} across my documents and ledger:\n"
            "1. Call `search_financial_documents` to retrieve statement sections citing fees.\n"
            "2. Call `search_transactions` to verify matching debit entries or refunds.\n"
            "Provide findings with exact [C#] document citations and transaction details."
        )

    return mcp


async def describe_mcp_capabilities(mcp: MCPServer) -> dict[str, Any]:
    """Return a JSON-serializable summary of tools, resources, and prompts on ``mcp``."""
    tools = await mcp.list_tools()
    resources = await mcp.list_resources()
    prompts = await mcp.list_prompts()
    return {
        "server_name": mcp.name,
        "read_only": True,
        "tools": [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.input_schema,
            }
            for tool in tools
        ],
        "resources": [
            {
                "uri": res.uri,
                "name": res.name,
                "description": res.description,
                "mime_type": res.mime_type,
            }
            for res in resources
        ],
        "prompts": [
            {
                "name": prompt.name,
                "description": prompt.description,
            }
            for prompt in prompts
        ],
    }
