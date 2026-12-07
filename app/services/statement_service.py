"""Application service for Statement registration, upload deduplication, and reconciliation."""

import hashlib
import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DomainValidationError, NotFoundError
from app.models.financial_account import AccountType, FinancialAccount
from app.models.statement import Statement, StatementProcessingStatus, StatementType
from app.models.user import User
from app.repositories.account_repository import FinancialAccountRepository
from app.repositories.ingestion_job_repository import IngestionJobRepository
from app.repositories.statement_repository import StatementRepository
from app.schemas.statement import (
    StatementAccountSummary,
    StatementCreate,
    StatementCreateResponse,
    StatementListResponse,
    StatementReconciliationResponse,
    StatementResponse,
    StatementUpdate,
)


def compute_file_hash(content: bytes) -> str:
    """Return the lowercase SHA-256 hex digest of raw statement bytes."""
    return hashlib.sha256(content).hexdigest()


def _serialize_statement(
    statement: Statement,
    *,
    account: FinancialAccount | None = None,
) -> StatementResponse:
    """Serialize a ``Statement`` ORM object without touching unloaded relationships."""
    resolved_account = account if account is not None else statement.account
    account_summary = (
        StatementAccountSummary.model_validate(resolved_account)
        if resolved_account is not None
        else None
    )
    return StatementResponse(
        id=statement.id,
        account_id=statement.account_id,
        statement_type=statement.statement_type,
        file_name=statement.file_name,
        file_hash=statement.file_hash,
        storage_location=statement.storage_location,
        statement_period_start=statement.statement_period_start,
        statement_period_end=statement.statement_period_end,
        opening_balance=statement.opening_balance,
        closing_balance=statement.closing_balance,
        total_debits=statement.total_debits,
        total_credits=statement.total_credits,
        due_date=statement.due_date,
        minimum_due=statement.minimum_due,
        processing_status=statement.processing_status,
        ingestion_job_id=statement.ingestion_job_id,
        created_at=statement.created_at,
        updated_at=statement.updated_at,
        account=account_summary,
    )


def _compute_expected_closing(
    *,
    statement_type: StatementType,
    opening: Decimal,
    debits: Decimal,
    credits: Decimal,
) -> Decimal:
    """Compute closing balance from opening, debits, and credits using ledger sign rules."""
    if statement_type == StatementType.CREDIT_CARD:
        # Card liability increases on debits (charges) and decreases on credits (payments/refunds).
        return opening + debits - credits
    # Bank asset increases on credits (deposits) and decreases on debits (withdrawals).
    return opening + credits - debits


class StatementService:
    """Manages statement documents, duplicate upload detection, and balance reconciliation."""

    def __init__(self, session: AsyncSession) -> None:
        """Initialize the statement service with session-bound repositories."""
        self.session = session
        self.statement_repo = StatementRepository(session)
        self.account_repo = FinancialAccountRepository(session)
        self.job_repo = IngestionJobRepository(session)

    async def register_statement(
        self,
        user: User,
        payload: StatementCreate,
    ) -> StatementCreateResponse:
        """Register a statement document with account ownership and hash deduplication."""
        account = await self.account_repo.get_by_id_for_user(
            payload.account_id,
            user.id,
            include_card=False,
        )
        if account is None:
            raise NotFoundError("Financial account not found")

        if (
            payload.statement_type == StatementType.CREDIT_CARD
            and account.account_type != AccountType.CREDIT_CARD
        ):
            raise DomainValidationError(
                "credit_card statements must link to a credit_card account"
            )
        if (
            payload.statement_type == StatementType.BANK
            and account.account_type == AccountType.CREDIT_CARD
        ):
            raise DomainValidationError(
                "bank statements cannot be linked to a credit_card account"
            )

        if payload.ingestion_job_id is not None:
            job = await self.job_repo.get_by_id_for_user(payload.ingestion_job_id, user.id)
            if job is None:
                raise NotFoundError("Ingestion job not found")

        existing = await self.statement_repo.get_by_user_file_hash(user.id, payload.file_hash)
        if existing is not None:
            return StatementCreateResponse(
                statement=_serialize_statement(existing),
                duplicate_detected=True,
            )

        statement = Statement(
            user_id=user.id,
            account_id=account.id,
            statement_type=payload.statement_type,
            file_name=payload.file_name.strip(),
            file_hash=payload.file_hash,
            storage_location=payload.storage_location,
            statement_period_start=payload.statement_period_start,
            statement_period_end=payload.statement_period_end,
            opening_balance=payload.opening_balance,
            closing_balance=payload.closing_balance,
            total_debits=payload.total_debits,
            total_credits=payload.total_credits,
            due_date=payload.due_date,
            minimum_due=payload.minimum_due,
            processing_status=payload.processing_status,
            ingestion_job_id=payload.ingestion_job_id,
        )
        await self.statement_repo.add(statement)
        return StatementCreateResponse(
            statement=_serialize_statement(statement, account=account),
            duplicate_detected=False,
        )

    async def upload_statement(
        self,
        user: User,
        *,
        account_id: uuid.UUID,
        statement_type: StatementType,
        file_name: str,
        file_bytes: bytes,
        statement_period_start: date | None = None,
        statement_period_end: date | None = None,
        opening_balance: Decimal | None = None,
        closing_balance: Decimal | None = None,
    ) -> StatementCreateResponse:
        """Compute SHA-256 hash for uploaded bytes and register the Statement."""
        if not file_bytes:
            raise DomainValidationError("Uploaded statement file cannot be empty")
        file_hash = compute_file_hash(file_bytes)
        payload = StatementCreate(
            account_id=account_id,
            statement_type=statement_type,
            file_name=file_name,
            file_hash=file_hash,
            statement_period_start=statement_period_start,
            statement_period_end=statement_period_end,
            opening_balance=opening_balance,
            closing_balance=closing_balance,
        )
        return await self.register_statement(user, payload)

    async def list_statements(
        self,
        user: User,
        *,
        account_id: uuid.UUID | None = None,
        statement_type: StatementType | None = None,
        processing_status: StatementProcessingStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> StatementListResponse:
        """List statements owned by ``user`` with pagination."""
        rows, total = await self.statement_repo.list_by_user(
            user.id,
            account_id=account_id,
            statement_type=statement_type,
            processing_status=processing_status,
            limit=limit,
            offset=offset,
        )
        items = [_serialize_statement(row) for row in rows]
        return StatementListResponse(items=items, total=total, limit=limit, offset=offset)

    async def get_statement(
        self,
        user: User,
        statement_id: uuid.UUID,
    ) -> StatementResponse:
        """Fetch a single Statement owned by ``user``."""
        statement = await self.statement_repo.get_by_id_for_user(
            statement_id,
            user.id,
            include_account=True,
        )
        if statement is None:
            raise NotFoundError("Statement not found")
        return _serialize_statement(statement)

    async def update_statement(
        self,
        user: User,
        statement_id: uuid.UUID,
        payload: StatementUpdate,
    ) -> StatementResponse:
        """Update extracted statement metadata, balances, or processing status."""
        statement = await self.statement_repo.get_by_id_for_user(
            statement_id,
            user.id,
            include_account=True,
        )
        if statement is None:
            raise NotFoundError("Statement not found")

        updates = payload.model_dump(exclude_unset=True)
        if "ingestion_job_id" in updates and updates["ingestion_job_id"] is not None:
            job = await self.job_repo.get_by_id_for_user(updates["ingestion_job_id"], user.id)
            if job is None:
                raise NotFoundError("Ingestion job not found")

        for field_name in (
            "storage_location",
            "statement_period_start",
            "statement_period_end",
            "opening_balance",
            "closing_balance",
            "total_debits",
            "total_credits",
            "due_date",
            "minimum_due",
            "processing_status",
            "ingestion_job_id",
        ):
            if field_name in updates:
                setattr(statement, field_name, updates[field_name])

        if (
            statement.statement_period_start is not None
            and statement.statement_period_end is not None
            and statement.statement_period_end < statement.statement_period_start
        ):
            raise DomainValidationError(
                "statement_period_end must be on or after statement_period_start"
            )

        await self.statement_repo.flush()
        await self.statement_repo.refresh(statement, attribute_names=["updated_at"])
        return _serialize_statement(statement)

    async def reconcile_statement(
        self,
        user: User,
        statement_id: uuid.UUID,
    ) -> StatementReconciliationResponse:
        """Check extracted statement balances against canonical ledger transactions."""
        statement = await self.statement_repo.get_by_id_for_user(
            statement_id,
            user.id,
            include_account=False,
        )
        if statement is None:
            raise NotFoundError("Statement not found")

        expected_closing_from_totals: Decimal | None = None
        internal_discrepancy: Decimal | None = None
        if (
            statement.opening_balance is not None
            and statement.total_debits is not None
            and statement.total_credits is not None
        ):
            expected_closing_from_totals = _compute_expected_closing(
                statement_type=statement.statement_type,
                opening=statement.opening_balance,
                debits=statement.total_debits,
                credits=statement.total_credits,
            )
            if statement.closing_balance is not None:
                internal_discrepancy = expected_closing_from_totals - statement.closing_balance

        linked_debits, linked_credits, linked_count = (
            await self.statement_repo.sum_statement_linked_transactions(statement.id, user.id)
        )
        if linked_count > 0:
            ledger_debits, ledger_credits, ledger_count = (
                linked_debits,
                linked_credits,
                linked_count,
            )
            source_scope = "statement_linked"
        elif (
            statement.statement_period_start is not None
            and statement.statement_period_end is not None
        ):
            ledger_debits, ledger_credits, ledger_count = (
                await self.statement_repo.sum_account_period_transactions(
                    statement.account_id,
                    user.id,
                    period_start=statement.statement_period_start,
                    period_end=statement.statement_period_end,
                )
            )
            source_scope = "account_period"
        else:
            ledger_debits, ledger_credits, ledger_count = Decimal("0.00"), Decimal("0.00"), 0
            source_scope = "none"

        ledger_computed_closing: Decimal | None = None
        ledger_discrepancy: Decimal | None = None
        if statement.opening_balance is not None:
            ledger_computed_closing = _compute_expected_closing(
                statement_type=statement.statement_type,
                opening=statement.opening_balance,
                debits=ledger_debits,
                credits=ledger_credits,
            )
            if statement.closing_balance is not None:
                ledger_discrepancy = ledger_computed_closing - statement.closing_balance

        is_balanced = (
            ledger_discrepancy is not None
            and ledger_discrepancy == Decimal("0.00")
            and (internal_discrepancy is None or internal_discrepancy == Decimal("0.00"))
        )

        return StatementReconciliationResponse(
            statement_id=statement.id,
            statement_type=statement.statement_type,
            opening_balance=statement.opening_balance,
            closing_balance=statement.closing_balance,
            statement_debits=statement.total_debits,
            statement_credits=statement.total_credits,
            expected_closing_from_statement_totals=expected_closing_from_totals,
            statement_internal_discrepancy=internal_discrepancy,
            ledger_debits=ledger_debits,
            ledger_credits=ledger_credits,
            ledger_transaction_count=ledger_count,
            ledger_computed_closing=ledger_computed_closing,
            ledger_vs_closing_discrepancy=ledger_discrepancy,
            is_balanced=is_balanced,
            source_scope=source_scope,
        )
