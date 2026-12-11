"""Application service for canonical Transactions and TransactionSource provenance."""

import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BadRequestError, ConflictError, NotFoundError
from app.models.financial_account import AccountType, FinancialAccount
from app.models.raw_financial_record import (
    EmailClassification,
    RawFinancialRecord,
    RawSourceType,
    RecordProcessingStatus,
)
from app.models.transaction import (
    PaymentMethod,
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
    RawRecordBatchPromoteRequest,
    RawRecordBatchPromoteResponse,
    RawRecordTransactionCreate,
    TransactionAccountSummary,
    TransactionCreate,
    TransactionCreateResponse,
    TransactionListResponse,
    TransactionResponse,
    TransactionSourceCreate,
    TransactionSourceResponse,
    TransactionUpdate,
    UnmatchedRawRecordSummary,
)

_HINT_LAST4_RE = re.compile(r"(\d{4})\b")


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _should_adjust_balance(
    account: FinancialAccount,
    *,
    status: TransactionStatus,
    occurred_at: datetime,
    explicit: bool | None = None,
) -> bool:
    """Return True when a transaction should update ``account.current_balance``."""
    if status == TransactionStatus.PENDING:
        return False
    if explicit is not None:
        return explicit
    anchor = account.balance_as_of or account.created_at
    if anchor is None:
        return True
    return _as_utc(occurred_at) >= _as_utc(anchor)


def _apply_account_balance_delta(
    account: FinancialAccount,
    *,
    direction: TransactionDirection,
    amount: Decimal,
    invert: bool = False,
) -> None:
    """Apply (or reverse when ``invert=True``) a transaction's balance effect."""
    delta = -amount if invert else amount
    if account.account_type == AccountType.CREDIT_CARD:
        # Credit card balance represents debt owed: DEBIT increases debt, CREDIT reduces it.
        if direction == TransactionDirection.DEBIT:
            account.current_balance += delta
        else:
            account.current_balance -= delta
    else:
        if direction == TransactionDirection.CREDIT:
            account.current_balance += delta
        else:
            account.current_balance -= delta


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
        raw_merchant = (
            payload.merchant_name
            if "merchant_name" in payload.model_fields_set
            else (
                str(extracted["merchant_name"])
                if extracted.get("merchant_name")
                else None
            )
        )
        raw_description = payload.description or record.subject or ""

        from app.schemas.normalization import TransactionNormalizeRequest
        from app.services.transaction_normalization_service import normalize_transaction_data

        norm = normalize_transaction_data(
            TransactionNormalizeRequest(
                description=raw_description,
                merchant_name=raw_merchant,
                amount=payload.amount,
                currency=currency,
                occurred_at=occurred_at,
                direction=payload.direction.value,
                kind=payload.kind.value,
                payment_method=payload.payment_method.value,
                reference_number=(
                    str(extracted["reference_number"])
                    if extracted.get("reference_number")
                    else None
                ),
            )
        )
        merchant_name = norm.cleaned_merchant_name or raw_merchant
        description = norm.normalized_description or raw_description
        notes = payload.notes
        if (
            not notes
            and record.subject
            and description.strip() != record.subject.strip()
        ):
            notes = f"Original email: {record.subject.strip()}"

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
                norm.account_hint
                or (
                    str(extracted["account_hint"])
                    if extracted.get("account_hint")
                    else None
                )
            ),
            reference_number=(
                norm.reference_number
                or (
                    str(extracted["reference_number"])
                    if extracted.get("reference_number")
                    else None
                )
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
            currency=norm.currency or currency,
            occurred_at=occurred_at,
            merchant_name=merchant_name,
            description=description,
            category=payload.category,
            subcategory=payload.subcategory,
            meal_context=payload.meal_context,
            payment_method=payload.payment_method,
            status=payload.status,
            notes=notes,
            source=source,
        )
        return await self.create_transaction(user, transaction_payload)

    async def create_transaction(
        self,
        user: User,
        payload: TransactionCreate,
        *,
        implicit_source_type: TransactionSourceType = TransactionSourceType.MANUAL_FORM,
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
                source_type=implicit_source_type,
                external_ref=f"{implicit_source_type.value}:{tx.id}",
                is_primary=True,
                raw_text=(
                    "Recorded by the AI assistant"
                    if implicit_source_type == TransactionSourceType.MANUAL_NL
                    else None
                ),
                extracted_amount=payload.amount,
                extracted_currency=payload.currency,
                extracted_at=payload.occurred_at,
                extracted_payment_method=payload.payment_method.value,
                extracted_account_hint=None,
                reference_number=None,
                confidence=Decimal("1.000"),
            )

        await self.source_repo.add(source)
        if _should_adjust_balance(
            account,
            status=tx.status,
            occurred_at=tx.occurred_at,
            explicit=payload.adjust_account_balance,
        ):
            _apply_account_balance_delta(
                account,
                direction=tx.direction,
                amount=tx.amount,
            )
            account.balance_as_of = datetime.now(UTC)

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
        """Delete a user's canonical Transaction and reverse recent balance impact."""
        tx = await self.tx_repo.get_by_id_for_user(
            transaction_id,
            user.id,
            include_sources=False,
            include_account=True,
        )
        if tx is None:
            raise NotFoundError("Transaction not found")
        if tx.account is not None and _should_adjust_balance(
            tx.account,
            status=tx.status,
            occurred_at=tx.occurred_at,
        ):
            _apply_account_balance_delta(
                tx.account,
                direction=tx.direction,
                amount=tx.amount,
                invert=True,
            )
        await self.tx_repo.delete(tx)
        await self.tx_repo.flush()

    @staticmethod
    def _extract_hint_digits(raw: object) -> str | None:
        if not isinstance(raw, str) or not raw.strip():
            return None
        m = _HINT_LAST4_RE.search(raw.strip())
        return m.group(1) if m else None

    @staticmethod
    def _parse_extracted_payment_method(raw: object) -> PaymentMethod:
        if isinstance(raw, str):
            try:
                return PaymentMethod(raw.strip().lower())
            except ValueError:
                pass
        return PaymentMethod.BANK_TRANSFER

    @staticmethod
    def _parse_extracted_kind(
        raw_kind: object,
        direction: TransactionDirection,
    ) -> TransactionKind:
        if isinstance(raw_kind, str):
            try:
                return TransactionKind(raw_kind.strip().lower())
            except ValueError:
                pass
        return (
            TransactionKind.INCOME
            if direction == TransactionDirection.CREDIT
            else TransactionKind.EXPENSE
        )

    def _match_account_for_record(
        self,
        record: RawFinancialRecord,
        extracted: dict[str, object],
        accounts_by_digits: dict[str, list[FinancialAccount]],
        active_accounts: list[FinancialAccount],
        *,
        default_account_id: uuid.UUID | None,
        fallback_to_single_active: bool,
    ) -> tuple[uuid.UUID | None, str | None, str | None]:
        """Match an extracted record's account_hint against user accounts/cards."""
        digits = self._extract_hint_digits(extracted.get("account_hint"))
        if digits is not None:
            candidates = accounts_by_digits.get(digits, [])
            if len(candidates) == 1:
                return candidates[0].id, digits, None
            if len(candidates) > 1:
                prefers_card = (
                    record.classification == EmailClassification.CARD_ALERT
                    or extracted.get("payment_method") == PaymentMethod.CREDIT_CARD.value
                )
                narrowed = [
                    acc
                    for acc in candidates
                    if (acc.account_type == AccountType.CREDIT_CARD) == prefers_card
                ]
                if len(narrowed) == 1:
                    return narrowed[0].id, digits, None
                return None, digits, "ambiguous_account_hint"
            return None, digits, "unmatched_account_hint"

        if default_account_id is not None:
            return default_account_id, None, None
        if fallback_to_single_active and len(active_accounts) == 1:
            return active_accounts[0].id, None, None
        return None, None, "missing_account_hint"

    async def promote_extracted_records_batch(
        self,
        user: User,
        payload: RawRecordBatchPromoteRequest,
        *,
        categorizer: Callable[[uuid.UUID], Awaitable[TransactionResponse]] | None = None,
    ) -> RawRecordBatchPromoteResponse:
        """Auto-promote extracted Gmail records matching owned accounts into ledger rows."""
        if payload.default_account_id is not None:
            default_acc = await self.account_repo.get_by_id_for_user(
                payload.default_account_id,
                user.id,
                include_card=False,
            )
            if default_acc is None:
                raise NotFoundError("Default financial account not found")

        active_accounts = await self.account_repo.list_by_user(
            user.id,
            active_only=True,
            include_card=True,
        )
        accounts_by_digits: dict[str, list[FinancialAccount]] = {}
        for acc in active_accounts:
            keys = {
                self._extract_hint_digits(acc.masked_number),
                self._extract_hint_digits(
                    acc.credit_card.last_four_digits if acc.credit_card else None
                ),
            }
            for key in keys:
                if key:
                    accounts_by_digits.setdefault(key, []).append(acc)

        records = await self.raw_record_repo.list_pending_for_stage(
            user.id,
            processing_status=RecordProcessingStatus.EXTRACTED,
            limit=payload.limit,
        )

        promoted_items: list[TransactionResponse] = []
        unmatched_items: list[UnmatchedRawRecordSummary] = []
        promoted = 0
        skipped_existing = 0
        needs_account_review = 0
        duplicates_flagged = 0
        skipped_incomplete = 0

        for record in records:
            if record.classification in (
                EmailClassification.STATEMENT,
                EmailClassification.BILL_REMINDER,
                EmailClassification.IGNORED,
            ):
                continue

            extracted: dict[str, object] = dict(record.extracted_payload or {})
            raw_amt = extracted.get("amount")
            amount: Decimal | None = None
            if raw_amt is not None:
                try:
                    parsed_amt = Decimal(str(raw_amt))
                    if parsed_amt > Decimal("0"):
                        amount = parsed_amt
                except (InvalidOperation, ValueError):
                    amount = None

            raw_dir = extracted.get("direction")
            direction: TransactionDirection | None = None
            if isinstance(raw_dir, str):
                try:
                    direction = TransactionDirection(raw_dir.strip().lower())
                except ValueError:
                    direction = None

            hint_digits = self._extract_hint_digits(extracted.get("account_hint"))
            if amount is None or direction is None:
                skipped_incomplete += 1
                unmatched_items.append(
                    UnmatchedRawRecordSummary(
                        record_id=record.id,
                        subject=record.subject,
                        received_at=record.received_at,
                        account_hint=hint_digits,
                        amount=amount,
                        reason="incomplete_extraction",
                    )
                )
                continue

            matched_account_id, hint_digits, match_issue = self._match_account_for_record(
                record,
                extracted,
                accounts_by_digits,
                active_accounts,
                default_account_id=payload.default_account_id,
                fallback_to_single_active=payload.fallback_to_single_active_account,
            )
            if matched_account_id is None:
                needs_account_review += 1
                unmatched_items.append(
                    UnmatchedRawRecordSummary(
                        record_id=record.id,
                        subject=record.subject,
                        received_at=record.received_at,
                        account_hint=hint_digits,
                        amount=amount,
                        reason=match_issue or "missing_account_hint",
                    )
                )
                continue

            kind = self._parse_extracted_kind(extracted.get("kind"), direction)
            payment_method = self._parse_extracted_payment_method(extracted.get("payment_method"))
            promote_req = RawRecordTransactionCreate(
                account_id=matched_account_id,
                direction=direction,
                kind=kind,
                amount=amount,
                payment_method=payment_method,
                confirm_potential_duplicates=payload.confirm_potential_duplicates,
            )
            try:
                created_res = await self.create_from_raw_record(user, record.id, promote_req)
            except ConflictError:
                duplicates_flagged += 1
                unmatched_items.append(
                    UnmatchedRawRecordSummary(
                        record_id=record.id,
                        subject=record.subject,
                        received_at=record.received_at,
                        account_hint=hint_digits,
                        amount=amount,
                        reason="potential_duplicate",
                    )
                )
                continue

            if not created_res.created:
                skipped_existing += 1
                continue

            tx_out = created_res.transaction
            if payload.auto_categorize and categorizer is not None:
                tx_out = await categorizer(tx_out.id)

            promoted += 1
            promoted_items.append(tx_out)

        return RawRecordBatchPromoteResponse(
            scanned=len(records),
            promoted=promoted,
            skipped_existing=skipped_existing,
            needs_account_review=needs_account_review,
            duplicates_flagged=duplicates_flagged,
            skipped_incomplete=skipped_incomplete,
            transactions=promoted_items,
            unmatched_records=unmatched_items,
        )
