"""API endpoints for canonical Transactions and TransactionSource provenance."""

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.api.dependencies import CurrentUser, DbSession
from app.models.transaction import (
    TransactionDirection,
    TransactionKind,
    TransactionStatus,
)
from app.schemas.categorization import (
    CategoryOverrideRequest,
    TransactionBatchCategorizeRequest,
    TransactionBatchCategorizeResponse,
    TransactionCategorizeApplyRequest,
    TransactionCategorizeApplyResponse,
)
from app.schemas.normalization import (
    NormalizedTransactionResult,
    TransactionNormalizeApplyRequest,
    TransactionNormalizeRequest,
)
from app.schemas.transaction import (
    RawRecordBatchPromoteRequest,
    RawRecordBatchPromoteResponse,
    RawRecordTransactionCreate,
    TransactionCreate,
    TransactionCreateResponse,
    TransactionListResponse,
    TransactionResponse,
    TransactionSourceCreate,
    TransactionSourceResponse,
    TransactionUpdate,
)
from app.services.merchant_service import MerchantService
from app.services.transaction_categorization_service import TransactionCategorizationService
from app.services.transaction_normalization_service import TransactionNormalizationService
from app.services.transaction_service import TransactionService

router = APIRouter()


def get_transaction_service(session: DbSession) -> TransactionService:
    """Provide a TransactionService bound to the active request DB session."""
    return TransactionService(session)


def get_transaction_normalization_service(
    session: DbSession,
) -> TransactionNormalizationService:
    """Provide a TransactionNormalizationService bound to the active request DB session."""
    return TransactionNormalizationService(session)


def get_merchant_service_for_tx(session: DbSession) -> MerchantService:
    """Provide a MerchantService bound to the active request DB session."""
    return MerchantService(session)


def get_categorization_service_for_tx(
    session: DbSession,
) -> TransactionCategorizationService:
    """Provide a TransactionCategorizationService bound to the active DB session."""
    return TransactionCategorizationService(session)


TransactionServiceDep = Annotated[TransactionService, Depends(get_transaction_service)]
NormalizationServiceDep = Annotated[
    TransactionNormalizationService,
    Depends(get_transaction_normalization_service),
]
TxMerchantServiceDep = Annotated[MerchantService, Depends(get_merchant_service_for_tx)]
TxCategorizationServiceDep = Annotated[
    TransactionCategorizationService,
    Depends(get_categorization_service_for_tx),
]


@router.post(
    "/categorize-batch",
    response_model=TransactionBatchCategorizeResponse,
    summary="Categorize uncategorized user transactions in batch",
)
async def categorize_transactions_batch(
    payload: TransactionBatchCategorizeRequest,
    current_user: CurrentUser,
    service: TxCategorizationServiceDep,
) -> TransactionBatchCategorizeResponse:
    """Batch-classify transactions using deterministic rules, merchants, and optional LLM."""
    return await service.categorize_batch(current_user, payload)


@router.post(
    "/normalize",
    response_model=NormalizedTransactionResult,
    summary="Normalize raw transaction descriptions, merchants, dates, currencies, and refs",
)
async def normalize_transaction_payload(
    payload: TransactionNormalizeRequest,
    current_user: CurrentUser,
    service: NormalizationServiceDep,
) -> NormalizedTransactionResult:
    """Standardize raw transaction attributes while preserving the original description."""
    _ = current_user
    return service.normalize_payload(payload)


@router.post(
    "/normalize-record/{raw_record_id}",
    response_model=NormalizedTransactionResult,
    summary="Normalize an extracted RawFinancialRecord without mutating source history",
)
async def normalize_raw_financial_record(
    raw_record_id: uuid.UUID,
    current_user: CurrentUser,
    service: NormalizationServiceDep,
) -> NormalizedTransactionResult:
    """Normalize extracted transaction fields from a stored raw financial record."""
    return await service.normalize_raw_record(current_user, raw_record_id)


@router.get(
    "",
    response_model=TransactionListResponse,
    summary="List canonical transactions",
)
async def list_transactions(
    current_user: CurrentUser,
    service: TransactionServiceDep,
    account_id: Annotated[uuid.UUID | None, Query()] = None,
    kind: Annotated[TransactionKind | None, Query()] = None,
    direction: Annotated[TransactionDirection | None, Query()] = None,
    category: Annotated[str | None, Query()] = None,
    tx_status: Annotated[TransactionStatus | None, Query(alias="status")] = None,
    start_at: Annotated[datetime | None, Query()] = None,
    end_at: Annotated[datetime | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> TransactionListResponse:
    """List paginated canonical transactions for the current user."""
    return await service.list_transactions(
        current_user,
        account_id=account_id,
        kind=kind,
        direction=direction,
        category=category,
        status=tx_status,
        start_at=start_at,
        end_at=end_at,
        limit=limit,
        offset=offset,
    )


@router.post(
    "",
    response_model=TransactionCreateResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a canonical transaction",
)
async def create_transaction(
    payload: TransactionCreate,
    current_user: CurrentUser,
    service: TransactionServiceDep,
) -> TransactionCreateResponse:
    """Create a canonical transaction with initial provenance and duplicate hints."""
    return await service.create_transaction(current_user, payload)


@router.post(
    "/promote-batch",
    response_model=RawRecordBatchPromoteResponse,
    summary="Auto-promote extracted Gmail records matching user accounts into ledger transactions",
)
async def promote_extracted_records_batch(
    payload: RawRecordBatchPromoteRequest,
    current_user: CurrentUser,
    service: TransactionServiceDep,
    categorization_service: TxCategorizationServiceDep,
) -> RawRecordBatchPromoteResponse:
    """Promote clean extracted records linked via account_hint, skipping ambiguous ones."""

    async def _categorize(tx_id: uuid.UUID) -> TransactionResponse:
        res = await categorization_service.categorize_transaction(
            current_user,
            tx_id,
            TransactionCategorizeApplyRequest(
                overwrite=False,
                use_llm_fallback=payload.use_llm_fallback,
                resolve_merchant_first=True,
            ),
        )
        return res.transaction

    return await service.promote_extracted_records_batch(
        current_user,
        payload,
        categorizer=_categorize if payload.auto_categorize else None,
    )


@router.post(
    "/from-raw-record/{raw_record_id}",
    response_model=TransactionCreateResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a reviewed ledger transaction from an extracted Gmail record",
)
async def create_transaction_from_raw_record(
    raw_record_id: uuid.UUID,
    payload: RawRecordTransactionCreate,
    current_user: CurrentUser,
    service: TransactionServiceDep,
    categorization_service: TxCategorizationServiceDep,
    auto_categorize: Annotated[bool, Query()] = False,
) -> TransactionCreateResponse:
    """Promote an extracted Gmail record after the user reviews and confirms its details."""
    res = await service.create_from_raw_record(current_user, raw_record_id, payload)
    if res.created and auto_categorize:
        cat_res = await categorization_service.categorize_transaction(
            current_user,
            res.transaction.id,
            TransactionCategorizeApplyRequest(
                overwrite=False,
                resolve_merchant_first=True,
            ),
        )
        return TransactionCreateResponse(
            transaction=cat_res.transaction,
            created=res.created,
            potential_duplicate_ids=res.potential_duplicate_ids,
        )
    return res


@router.get(
    "/{transaction_id}",
    response_model=TransactionResponse,
    summary="Get a transaction by ID",
)
async def get_transaction(
    transaction_id: uuid.UUID,
    current_user: CurrentUser,
    service: TransactionServiceDep,
) -> TransactionResponse:
    """Retrieve a single canonical transaction and its provenance sources."""
    return await service.get_transaction(current_user, transaction_id)


@router.patch(
    "/{transaction_id}",
    response_model=TransactionResponse,
    summary="Update a canonical transaction",
)
async def update_transaction(
    transaction_id: uuid.UUID,
    payload: TransactionUpdate,
    current_user: CurrentUser,
    service: TransactionServiceDep,
) -> TransactionResponse:
    """Update mutable attributes on an existing canonical transaction."""
    return await service.update_transaction(current_user, transaction_id, payload)


@router.delete(
    "/{transaction_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a canonical transaction",
)
async def delete_transaction(
    transaction_id: uuid.UUID,
    current_user: CurrentUser,
    service: TransactionServiceDep,
) -> None:
    """Delete a canonical transaction owned by the current user."""
    await service.delete_transaction(current_user, transaction_id)


@router.post(
    "/{transaction_id}/normalize",
    response_model=TransactionResponse,
    summary="Normalize an existing canonical transaction while preserving raw description",
)
async def normalize_existing_transaction(
    transaction_id: uuid.UUID,
    current_user: CurrentUser,
    service: NormalizationServiceDep,
    payload: TransactionNormalizeApplyRequest | None = None,
) -> TransactionResponse:
    """Clean description/merchant/currency on a stored transaction and preserve original text."""
    return await service.normalize_existing_transaction(current_user, transaction_id, payload)


@router.post(
    "/{transaction_id}/resolve-merchant",
    response_model=TransactionResponse,
    summary="Resolve canonical merchant identity and default category for a transaction",
)
async def resolve_transaction_merchant(
    transaction_id: uuid.UUID,
    current_user: CurrentUser,
    service: TxMerchantServiceDep,
    apply_category_if_empty: Annotated[bool, Query()] = True,
) -> TransactionResponse:
    """Bind canonical Merchant ID/name and optionally apply merchant category."""
    return await service.resolve_transaction_merchant(
        current_user,
        transaction_id,
        apply_category_if_empty=apply_category_if_empty,
    )


@router.post(
    "/{transaction_id}/categorize",
    response_model=TransactionCategorizeApplyResponse,
    summary="Categorize a stored canonical transaction with confidence and provenance",
)
async def categorize_stored_transaction(
    transaction_id: uuid.UUID,
    current_user: CurrentUser,
    service: TxCategorizationServiceDep,
    payload: TransactionCategorizeApplyRequest | None = None,
) -> TransactionCategorizeApplyResponse:
    """Classify and persist category/subcategory on an existing transaction."""
    return await service.categorize_transaction(current_user, transaction_id, payload)


@router.post(
    "/{transaction_id}/category-override",
    response_model=TransactionCategorizeApplyResponse,
    summary="Override a transaction category and optionally teach the linked merchant",
)
async def override_transaction_category(
    transaction_id: uuid.UUID,
    payload: CategoryOverrideRequest,
    current_user: CurrentUser,
    service: TxCategorizationServiceDep,
) -> TransactionCategorizeApplyResponse:
    """Apply an explicit user category and persist merchant association learning."""
    return await service.override_category(current_user, transaction_id, payload)


@router.post(
    "/{transaction_id}/sources",
    response_model=TransactionSourceResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Attach a provenance source to a transaction",
)
async def attach_transaction_source(
    transaction_id: uuid.UUID,
    payload: TransactionSourceCreate,
    current_user: CurrentUser,
    service: TransactionServiceDep,
) -> TransactionSourceResponse:
    """Attach another email, statement line, or manual source to an existing transaction."""
    return await service.attach_source(current_user, transaction_id, payload)
