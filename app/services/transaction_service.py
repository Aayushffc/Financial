"""Application service for canonical Transactions and TransactionSource provenance."""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BadRequestError, ConflictError, NotFoundError
from app.models.financial_account import FinancialAccount
from app.models.raw_financial_record import (
    RawFinancialRecord,
    RawSourceType,
    RecordProcessingStatus,
)
from app.models.transaction import (
    Transaction,
    TransactionDirection,
    TransactionKind,
    TransactionStatus,
)
from app.models.transaction_source import TransactionSource, TransactionSourceType
from app.models.user import User
from app.repositories.account_repository import FinancialAccountRepository
from app.repositories.raw_financial_record_repository import RawFinancialRecordRepository
from app.repositories.transaction_repository import (
    TransactionRepository,
    TransactionSourceRepository,
)
from app.schemas.transaction import (
    RawRecordTransactionCreate,
    TransactionAccountSummary,
    TransactionCreate,
    TransactionCreateResponse,
    TransactionListResponse,
    TransactionResponse,
    TransactionSourceCreate,
    TransactionSourceResponse,
    TransactionUpdate,
)


def _serialize_source(source: TransactionSource) -> TransactionSourceResponse:
    """Convert a ``TransactionSource`` ORM instance to response schema."""
    return TransactionSourceResponse(
        id=source.id,
        transaction_id=source.transaction_id,
        raw_financial_record_id=source.raw_financial_record_id,
        statement_id=source.statement_id,
        source_type=source.source_type,
        external_ref=source.external_ref,
        is_primary=source.is_primary,
        raw_text=source.raw_text,
        extracted_amount=source.extracted_amount,
        extracted_currency=source.extracted_currency,
        extracted_at=source.extracted_at,
        extracted_payment_method=source.extracted_payment_method,
        extracted_account_hint=source.extracted_account_hint,
        reference_number=source.reference_number,
        confidence=source.confidence,
        created_at=source.created_at,
        updated_at=source.updated_at,
    )


def _serialize_transaction(
    tx: Transaction,
    *,
    account: FinancialAccount | None = None,
    sources: list[TransactionSource] | None = None,
) -> TransactionResponse:
    """Convert a ``Transaction`` ORM instance without touching unloaded relationships."""
    resolved_account = account if account is not None else tx.account
    account_summary = (
        TransactionAccountSummary.model_validate(resolved_account)
        if resolved_account is not None
        else None
    )
    resolved_sources = sources if sources is not None else tx.sources
    return TransactionResponse(
        id=tx.id,
        account_id=tx.account_id,
        direction=tx.direction,
        kind=tx.kind,
        amount=tx.amount,
        currency=tx.currency,
        occurred_at=tx.occurred_at,
        merchant_id=tx.merchant_id,
        merchant_name=tx.merchant_name,
        description=tx.description,
        category=tx.category,
        subcategory=tx.subcategory,
        meal_context=tx.meal_context,
        payment_method=tx.payment_method,
        status=tx.status,
        notes=tx.notes,
        created_at=tx.created_at,
        updated_at=tx.updated_at,
        account=account_summary,
        sources=[_serialize_source(source) for source in resolved_sources],
    )


class TransactionService:
    """Manages canonical transactions and multi-source provenance links."""

    def __init__(self, session: AsyncSession) -> None:
        """Initialize the transaction service with session-bound repositories."""
        self.session = session
        self.tx_repo = TransactionRepository(session)
        self.source_repo = TransactionSourceRepository(session)
        self.account_repo = FinancialAccountRepository(session)
        self.raw_record_repo = RawFinancialRecordRepository(session)

    async def _validate_raw_record(
        self,
        user_id: uuid.UUID,
        raw_financial_record_id: uuid.UUID | None,
    ) -> RawFinancialRecord | None:
        """Verify that an optional raw_financial_record_id belongs to ``user_id``."""
        if raw_financial_record_id is None:
            return None
        raw_record = await self.raw_record_repo.get_by_id_for_user(
            raw_financial_record_id,
            user_id,
            include_attachments=False,
        )
        if raw_record is None:
            raise NotFoundError("Raw financial record not found")
        return raw_record

    async def create_from_raw_record(
        self,
        user: User,
        raw_record_id: uuid.UUID,
        payload: RawRecordTransactionCreate,
    ) -> TransactionCreateResponse:
        """Promote a reviewed Gmail extraction into a canonical ledger transaction."""
        record = await self.raw_record_repo.get_by_id_for_user(
            raw_record_id,
            user.id,
            include_attachments=False,
        )
        if record is None:
            raise NotFoundError("Raw financial record not found")

        source_ref = f"raw-record:{record.id}"
        existing_source = await self.source_repo.get_by_user_source_ref(
            user.id,
            source_type=TransactionSourceType.GMAIL_EMAIL,
            external_ref=source_ref,
        )
        if existing_source is not None:
            existing_tx = await self.tx_repo.get_by_id_for_user(
                existing_source.transaction_id,
                user.id,
                include_sources=True,
                include_account=True,
            )
            if existing_tx is None:
                raise NotFoundError("Linked transaction not found")
            return TransactionCreateResponse(
                transaction=_serialize_transaction(existing_tx),
                created=False,
                potential_duplicate_ids=[],
            )

        if record.source_type != RawSourceType.GMAIL:
            raise BadRequestError("Only Gmail records can be promoted through this endpoint.")
        if record.processing_status != RecordProcessingStatus.EXTRACTED:
            raise ConflictError("Only extracted raw records can be promoted.")

        account = await self.account_repo.get_by_id_for_user(
            payload.account_id,
            user.id,
            include_card=False,
        )
        if account is None:
            raise NotFoundError("Financial account not found")

        extracted = record.extracted_payload or {}
        occurred_at = payload.occurred_at or record.received_at
        currency = (
            payload.currency
            or str(extracted.get("currency") or account.currency or user.default_currency)
        )
        merchant_name = (
            payload.merchant_name
            if "merchant_name" in payload.model_fields_set
            else (
                str(extracted["merchant_name"])
                if extracted.get("merchant_name")
                else None
            )
        )
        description = payload.description or record.subject

        potential_duplicates = await self.tx_repo.find_duplicate_candidates(
            user.id,
            amount=payload.amount,
            occurred_at=occurred_at,
            account_id=payload.account_id,
        )
        if potential_duplicates and not payload.confirm_potential_duplicates:
            raise ConflictError(
                "Similar transactions exist; review them before confirming this import.",
                details={
                    "potential_duplicate_ids": [
                        str(transaction.id) for transaction in potential_duplicates
                    ]
                },
            )

        extracted_amount = extracted.get("amount")
        source = TransactionSourceCreate(
            source_type=TransactionSourceType.GMAIL_EMAIL,
            external_ref=source_ref,
            raw_financial_record_id=record.id,
            raw_text=record.subject,
            extracted_amount=(
                Decimal(str(extracted_amount)) if extracted_amount is not None else None
            ),
            extracted_currency=(
                str(extracted["currency"]) if extracted.get("currency") else None
            ),
            extracted_at=extracted.get("occurred_at") or record.received_at,
            extracted_payment_method=(
                str(extracted["payment_method"])
                if extracted.get("payment_method")
                else None
            ),
            extracted_account_hint=(
                str(extracted["account_hint"]) if extracted.get("account_hint") else None
            ),
            reference_number=(
                str(extracted["reference_number"])
                if extracted.get("reference_number")
                else None
            ),
            confidence=(
                Decimal(str(extracted["confidence"]))
                if extracted.get("confidence") is not None
                else None
            ),
        )
        transaction_payload = TransactionCreate(
            account_id=payload.account_id,
            direction=payload.direction,
            kind=payload.kind,
            amount=payload.amount,
            currency=currency,
            occurred_at=occurred_at,
            merchant_name=merchant_name,
            description=description,
            category=payload.category,
            subcategory=payload.subcategory,
            meal_context=payload.meal_context,
            payment_method=payload.payment_method,
            status=payload.status,
            notes=payload.notes,
            source=source,
        )
        return await self.create_transaction(user, transaction_payload)

    async def create_transaction(
        self,
        user: User,
        payload: TransactionCreate,
    ) -> TransactionCreateResponse:
        """Create a canonical Transaction with idempotent source handling and duplicate hints."""
        account = await self.account_repo.get_by_id_for_user(
            payload.account_id,
            user.id,
            include_card=False,
        )
        if account is None:
            raise NotFoundError("Financial account not found")

        raw_record: RawFinancialRecord | None = None
        if payload.source is not None:
            existing_source = await self.source_repo.get_by_user_source_ref(
                user.id,
                source_type=payload.source.source_type,
                external_ref=payload.source.external_ref,
            )
            if existing_source is not None:
                existing_tx = await self.tx_repo.get_by_id_for_user(
                    existing_source.transaction_id,
                    user.id,
                    include_sources=True,
                    include_account=True,
                )
                if existing_tx is None:
                    raise NotFoundError("Linked transaction not found")
                return TransactionCreateResponse(
                    transaction=_serialize_transaction(existing_tx),
                    created=False,
                    potential_duplicate_ids=[],
                )
            raw_record = await self._validate_raw_record(
                user.id,
                payload.source.raw_financial_record_id,
            )

        candidates = await self.tx_repo.find_duplicate_candidates(
            user.id,
            amount=payload.amount,
            occurred_at=payload.occurred_at,
            account_id=payload.account_id,
        )

        tx_id = uuid.uuid4()
        tx = Transaction(
            id=tx_id,
            user_id=user.id,
            account_id=payload.account_id,
            direction=payload.direction,
            kind=payload.kind,
            amount=payload.amount,
            currency=payload.currency,
            occurred_at=payload.occurred_at,
            merchant_name=payload.merchant_name.strip() if payload.merchant_name else None,
            description=payload.description.strip(),
            category=payload.category.strip() if payload.category else None,
            subcategory=payload.subcategory.strip() if payload.subcategory else None,
            meal_context=payload.meal_context,
            payment_method=payload.payment_method,
            status=payload.status,
            notes=payload.notes,
        )
        await self.tx_repo.add(tx)
        source_payload = payload.source
        if source_payload is not None:
            source = self._build_source(
                user_id=user.id,
                transaction_id=tx.id,
                payload=source_payload,
                force_primary=True,
            )
        else:
            source = TransactionSource(
                user_id=user.id,
                transaction_id=tx.id,
                raw_financial_record_id=None,
                source_type=TransactionSourceType.MANUAL_FORM,
                external_ref=f"manual:{tx.id}",
                is_primary=True,
                raw_text=None,
                extracted_amount=payload.amount,
                extracted_currency=payload.currency,
                extracted_at=payload.occurred_at,
                extracted_payment_method=payload.payment_method.value,
                extracted_account_hint=None,
                reference_number=None,
                confidence=Decimal("1.000"),
            )

        await self.source_repo.add(source)
        if raw_record is not None:
            raw_record.processing_status = RecordProcessingStatus.LINKED
        await self.session.commit()
        serialized = _serialize_transaction(tx, account=account, sources=[source])
        return TransactionCreateResponse(
            transaction=serialized,
            created=True,
            potential_duplicate_ids=[candidate.id for candidate in candidates],
        )

    def _build_source(
        self,
        *,
        user_id: uuid.UUID,
        transaction_id: uuid.UUID,
        payload: TransactionSourceCreate,
        force_primary: bool = False,
    ) -> TransactionSource:
        """Instantiate a TransactionSource entity from validated input."""
        return TransactionSource(
            user_id=user_id,
            transaction_id=transaction_id,
            raw_financial_record_id=payload.raw_financial_record_id,
            statement_id=payload.statement_id,
            source_type=payload.source_type,
            external_ref=payload.external_ref.strip(),
            is_primary=True if force_primary else payload.is_primary,
            raw_text=payload.raw_text,
            extracted_amount=payload.extracted_amount,
            extracted_currency=payload.extracted_currency,
            extracted_at=payload.extracted_at,
            extracted_payment_method=payload.extracted_payment_method,
            extracted_account_hint=payload.extracted_account_hint,
            reference_number=payload.reference_number,
            confidence=payload.confidence,
        )

    async def attach_source(
        self,
        user: User,
        transaction_id: uuid.UUID,
        payload: TransactionSourceCreate,
    ) -> TransactionSourceResponse:
        """Attach an additional provenance source to an existing Transaction."""
        tx = await self.tx_repo.get_by_id_for_user(
            transaction_id,
            user.id,
            include_sources=False,
            include_account=False,
        )
        if tx is None:
            raise NotFoundError("Transaction not found")

        existing = await self.source_repo.get_by_user_source_ref(
            user.id,
            source_type=payload.source_type,
            external_ref=payload.external_ref.strip(),
        )
        if existing is not None:
            if existing.transaction_id == transaction_id:
                return _serialize_source(existing)
            raise ConflictError("Source reference is already linked to another transaction")

        await self._validate_raw_record(user.id, payload.raw_financial_record_id)
        source = self._build_source(
            user_id=user.id,
            transaction_id=tx.id,
            payload=payload,
        )
        await self.source_repo.add(source)
        return _serialize_source(source)

    async def list_transactions(
        self,
        user: User,
        *,
        account_id: uuid.UUID | None = None,
        kind: TransactionKind | None = None,
        direction: TransactionDirection | None = None,
        category: str | None = None,
        status: TransactionStatus | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> TransactionListResponse:
        """Return paginated Transactions for ``user`` matching optional filters."""
        rows, total = await self.tx_repo.list_by_user(
            user.id,
            account_id=account_id,
            kind=kind,
            direction=direction,
            category=category,
            status=status,
            start_at=start_at,
            end_at=end_at,
            limit=limit,
            offset=offset,
        )
        items = [_serialize_transaction(tx) for tx in rows]
        return TransactionListResponse(
            items=items,
            total=total,
            limit=limit,
            offset=offset,
        )

    async def get_transaction(
        self,
        user: User,
        transaction_id: uuid.UUID,
    ) -> TransactionResponse:
        """Fetch a single Transaction with its account and provenance sources."""
        tx = await self.tx_repo.get_by_id_for_user(
            transaction_id,
            user.id,
            include_sources=True,
            include_account=True,
        )
        if tx is None:
            raise NotFoundError("Transaction not found")
        return _serialize_transaction(tx)

    async def update_transaction(
        self,
        user: User,
        transaction_id: uuid.UUID,
        payload: TransactionUpdate,
    ) -> TransactionResponse:
        """Update mutable fields on a user's canonical Transaction."""
        tx = await self.tx_repo.get_by_id_for_user(
            transaction_id,
            user.id,
            include_sources=True,
            include_account=True,
        )
        if tx is None:
            raise NotFoundError("Transaction not found")

        updates = payload.model_dump(exclude_unset=True)
        if "account_id" in updates and updates["account_id"] is not None:
            new_account = await self.account_repo.get_by_id_for_user(
                updates["account_id"],
                user.id,
                include_card=False,
            )
            if new_account is None:
                raise NotFoundError("Target financial account not found")
            tx.account_id = new_account.id
            tx.account = new_account

        for field_name in (
            "direction",
            "kind",
            "amount",
            "currency",
            "occurred_at",
            "description",
            "meal_context",
            "payment_method",
            "status",
            "notes",
        ):
            if field_name in updates:
                setattr(tx, field_name, updates[field_name])

        for optional_str in ("merchant_name", "category", "subcategory"):
            if optional_str in updates:
                val = updates[optional_str]
                cleaned = val.strip() if isinstance(val, str) and val.strip() else None
                setattr(tx, optional_str, cleaned)

        await self.tx_repo.flush()
        await self.tx_repo.refresh(tx, attribute_names=["updated_at"])
        return _serialize_transaction(tx)

    async def delete_transaction(
        self,
        user: User,
        transaction_id: uuid.UUID,
    ) -> None:
        """Delete a user's canonical Transaction and its cascaded provenance records."""
        tx = await self.tx_repo.get_by_id_for_user(
            transaction_id,
            user.id,
            include_sources=False,
            include_account=False,
        )
        if tx is None:
            raise NotFoundError("Transaction not found")
        await self.tx_repo.delete(tx)
        await self.tx_repo.flush()
