"""Version 1 API router aggregating all domain endpoint routers."""

from fastapi import APIRouter

from app.api.v1.endpoints.accounts import router as accounts_router
from app.api.v1.endpoints.ai_tools import router as ai_tools_router
from app.api.v1.endpoints.assistant import router as assistant_router
from app.api.v1.endpoints.auth import router as auth_router
from app.api.v1.endpoints.categories import router as categories_router
from app.api.v1.endpoints.credit_cards import router as credit_cards_router
from app.api.v1.endpoints.documents import router as documents_router
from app.api.v1.endpoints.evaluation import router as evaluation_router
from app.api.v1.endpoints.health import router as health_router
from app.api.v1.endpoints.ingestion import router as ingestion_router
from app.api.v1.endpoints.insights import router as insights_router
from app.api.v1.endpoints.integrations import router as integrations_router
from app.api.v1.endpoints.mcp import router as mcp_router
from app.api.v1.endpoints.merchants import router as merchants_router
from app.api.v1.endpoints.recurring import router as recurring_router
from app.api.v1.endpoints.statements import router as statements_router
from app.api.v1.endpoints.transaction_matches import router as transaction_matches_router
from app.api.v1.endpoints.transactions import router as transactions_router
from app.api.v1.endpoints.transfers import router as transfers_router

api_v1_router = APIRouter()
api_v1_router.include_router(health_router, tags=["health"])
api_v1_router.include_router(
    auth_router,
    prefix="/auth",
    tags=["auth"],
)
api_v1_router.include_router(
    insights_router,
    prefix="/insights",
    tags=["insights"],
)
api_v1_router.include_router(
    accounts_router,
    prefix="/accounts",
    tags=["accounts"],
)
api_v1_router.include_router(
    credit_cards_router,
    prefix="/credit-cards",
    tags=["credit-cards"],
)
api_v1_router.include_router(
    transactions_router,
    prefix="/transactions",
    tags=["transactions"],
)
api_v1_router.include_router(
    statements_router,
    prefix="/statements",
    tags=["statements"],
)
api_v1_router.include_router(
    transfers_router,
    prefix="/transfers",
    tags=["transfers"],
)
api_v1_router.include_router(
    transaction_matches_router,
    prefix="/transaction-matches",
    tags=["transaction-matches"],
)
api_v1_router.include_router(
    merchants_router,
    prefix="/merchants",
    tags=["merchants"],
)
api_v1_router.include_router(
    categories_router,
    prefix="/categories",
    tags=["categories"],
)
api_v1_router.include_router(
    recurring_router,
    prefix="/recurring",
    tags=["recurring"],
)
api_v1_router.include_router(
    documents_router,
    prefix="/documents",
    tags=["documents"],
)
api_v1_router.include_router(
    ai_tools_router,
    prefix="/ai-tools",
    tags=["ai-tools"],
)
api_v1_router.include_router(
    assistant_router,
    prefix="/assistant",
    tags=["assistant"],
)
api_v1_router.include_router(
    mcp_router,
    prefix="/mcp",
    tags=["mcp"],
)
api_v1_router.include_router(
    evaluation_router,
    prefix="/evaluation",
    tags=["evaluation"],
)
api_v1_router.include_router(
    integrations_router,
    prefix="/integrations",
    tags=["integrations"],
)
api_v1_router.include_router(
    ingestion_router,
    prefix="/ingestion",
    tags=["ingestion"],
)
