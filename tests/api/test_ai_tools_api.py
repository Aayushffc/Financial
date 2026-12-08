"""API tests for Phase 5 Batch 4 Financial AI Tool endpoints."""

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.dependencies import get_current_user
from app.db.session import get_db_session
from app.main import app
from app.models.user import User
from app.modules.ai_tools.registry import FinancialToolRegistry
from app.modules.ai_tools.schemas import ToolInvocationResult


class _FakeSession:
    async def commit(self) -> None:
        return None


@pytest.mark.asyncio
async def test_ai_tools_catalog_and_invoke_endpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = User(id=uuid.uuid4(), email="tools@example.com", full_name="Tools User", is_active=True)

    async def _override_session() -> Any:
        yield _FakeSession()

    async def _fake_invoke(
        self: FinancialToolRegistry,
        *,
        user: User,
        session: Any,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> ToolInvocationResult:
        _ = (self, session)
        if tool_name == "bad_tool":
            from app.core.exceptions import NotFoundError

            raise NotFoundError("Unknown AI financial tool: bad_tool")
        return ToolInvocationResult(
            tool_name=tool_name,
            data_source="sql_ledger",
            read_only=True,
            executed_at=datetime.now(UTC),
            source_summary=f"Scoped to {user.id}",
            data={"echo_args": arguments or {}},
        )

    monkeypatch.setattr(FinancialToolRegistry, "invoke", _fake_invoke)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_session] = _override_session

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            catalog_resp = await client.get("/api/v1/ai-tools")
            assert catalog_resp.status_code == 200
            catalog = catalog_resp.json()
            assert catalog["total"] == 9
            assert any(t["name"] == "compare_spending_periods" for t in catalog["tools"])

            invoke_resp = await client.post(
                "/api/v1/ai-tools/invoke",
                json={
                    "tool_name": "get_spending_summary",
                    "arguments": {"category": "food"},
                },
            )
            assert invoke_resp.status_code == 200
            body = invoke_resp.json()
            assert body["tool_name"] == "get_spending_summary"
            assert body["read_only"] is True
            assert body["data"]["echo_args"] == {"category": "food"}

            missing_resp = await client.post(
                "/api/v1/ai-tools/invoke",
                json={"tool_name": "bad_tool", "arguments": {}},
            )
            assert missing_resp.status_code == 404
    finally:
        app.dependency_overrides.clear()
