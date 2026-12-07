"""Application service for internal Transfers, card bill settlements, and reversals."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, DomainValidationError, NotFoundError
from app.models.financial_account import AccountType, FinancialAccount
from app.models.transaction import (
    PaymentMethod,
    Transaction,
    TransactionDirection,
    TransactionKind,
    TransactionStatus,
)
from app.models.transaction_source import TransactionSource, TransactionSourceType
from app.models.transfer import Transfer, TransferStatus, TransferType
from app.models.user import User
from app.repositories.account_repository import FinancialAccountRepository
from app.repositories.transaction_repository import (
    TransactionRepository,
    TransactionSourceRepository,
)
from app.repositories.transfer_repository import TransferRepository
from app.schemas.transaction import TransactionAccountSummary
from app.schemas.transfer import (
    TransferCreate,
    TransferListResponse,
    TransferResponse,
    TransferReverseRequest,
)


def _apply_balance_delta(
    account: FinancialAccount,
    *,
    direction: TransactionDirection,
    amount: Decimal,
) -> None:
    """Update asset or card liability balance consistently for a transfer leg."""
    if account.account_type == AccountType.CREDIT_CARD:
        # Credit card balance represents liability owed: DEBIT increases debt, CREDIT reduces it.
        if direction == TransactionDirection.DEBIT:
            account.current_balance += amount
        else:
            account.current_balance -= amount
    else:
        if direction == TransactionDirection.CREDIT:
            account.current_balance += amount
        else:
            account.current_balance -= amount


def _default_payment_method(account: FinancialAccount) -> PaymentMethod:
    """Choose a sensible PaymentMethod for generated transfer legs."""
    if account.account_type == AccountType.CASH:
        return PaymentMethod.CASH
    if account.account_type == AccountType.CREDIT_CARD:
        return PaymentMethod.CREDIT_CARD
    return PaymentMethod.BANK_TRANSFER


def _serialize_transfer(
    transfer: Transfer,
    *,
    from_account: FinancialAccount | None = None,
    to_account: FinancialAccount | None = None,
) -> TransferResponse:
    """Serialize a ``Transfer`` ORM entity without triggering unloaded relationships."""
    resolved_from = from_account if from_account is not None else transfer.from_account
    resolved_to = to_account if to_account is not None else transfer.to_account
    return TransferResponse(
        id=transfer.id,
        from_account_id=transfer.from_account_id,
        to_account_id=transfer.to_account_id,
        outgoing_transaction_id=transfer.outgoing_transaction_id,
        incoming_transaction_id=transfer.incoming_transaction_id,
        transfer_type=transfer.transfer_type,
        status=transfer.status,
        amount=transfer.amount,
        currency=transfer.currency,
        occurred_at=transfer.occurred_at,
        notes=transfer.notes,
        reversed_at=transfer.reversed_at,
        reversal_outgoing_transaction_id=transfer.reversal_outgoing_transaction_id,
        reversal_incoming_transaction_id=transfer.reversal_incoming_transaction_id,
        created_at=transfer.created_at,
        updated_at=transfer.updated_at,
        from_account=(
            TransactionAccountSummary.model_validate(resolved_from)
            if resolved_from is not None
            else None
        ),
        to_account=(
            TransactionAccountSummary.model_validate(resolved_to)
            if resolved_to is not None
            else None
        ),
    )


class TransferService:
    """Coordinates internal transfers, credit card settlements, and history-preserving reversals."""

    def __init__(self, session: AsyncSession) -> None:
        """Initialize the transfer service with session-bound repositories."""
        self.session = session
        self.transfer_repo = TransferRepository(session)
        self.account_repo = FinancialAccountRepository(session)
        self.tx_repo = TransactionRepository(session)
        self.source_repo = TransactionSourceRepository(session)

    async def create_transfer(
        self,
        user: User,
        payload: TransferCreate,
    ) -> TransferResponse:
        """Create a paired internal transfer (or validate and pair two existing legs)."""
        from_account = await self.account_repo.get_by_id_for_user(
            payload.from_account_id,
            user.id,
            include_card=False,
        )
        if from_account is None:
            raise NotFoundError("Source financial account not found")

        to_account = await self.account_repo.get_by_id_for_user(
            payload.to_account_id,
            user.id,
            include_card=False,
        )
        if to_account is None:
            raise NotFoundError("Destination financial account not found")

        if from_account.currency != payload.currency or to_account.currency != payload.currency:
            raise DomainValidationError(
                "Transfer currency must match both source and destination account currencies"
            )

        transfer_type = payload.transfer_type or (
            TransferType.CARD_BILL_PAYMENT
            if to_account.account_type == AccountType.CREDIT_CARD
            else TransferType.SELF_TRANSFER
        )
        if (
            transfer_type == TransferType.CARD_BILL_PAYMENT
            and to_account.account_type != AccountType.CREDIT_CARD
        ):
            raise DomainValidationError(
                "card_bill_payment transfers must target a credit_card account"
            )

        leg_kind = (
            TransactionKind.CARD_PAYMENT
            if transfer_type == TransferType.CARD_BILL_PAYMENT
            else TransactionKind.TRANSFER
        )

        transfer_id = uuid.uuid4()
        if (
            payload.outgoing_transaction_id is not None
            and payload.incoming_transaction_id is not None
        ):
            out_tx, in_tx = await self._validate_and_prepare_existing_legs(
                user_id=user.id,
                from_account=from_account,
                to_account=to_account,
                outgoing_tx_id=payload.outgoing_transaction_id,
                incoming_tx_id=payload.incoming_transaction_id,
                amount=payload.amount,
                currency=payload.currency,
                leg_kind=leg_kind,
            )
        else:
            out_tx, in_tx = await self._create_paired_legs(
                user_id=user.id,
                transfer_id=transfer_id,
                from_account=from_account,
                to_account=to_account,
                amount=payload.amount,
                currency=payload.currency,
                occurred_at=payload.occurred_at,
                leg_kind=leg_kind,
                transfer_type=transfer_type,
                notes=payload.notes,
            )

        transfer = Transfer(
            id=transfer_id,
            user_id=user.id,
            from_account_id=from_account.id,
            to_account_id=to_account.id,
            outgoing_transaction_id=out_tx.id,
            incoming_transaction_id=in_tx.id,
            transfer_type=transfer_type,
            status=TransferStatus.COMPLETED,
            amount=payload.amount,
            currency=payload.currency,
            occurred_at=payload.occurred_at,
            notes=payload.notes,
        )
        await self.transfer_repo.add(transfer)
        return _serialize_transfer(transfer, from_account=from_account, to_account=to_account)

    async def _validate_and_prepare_existing_legs(
        self,
        *,
        user_id: uuid.UUID,
        from_account: FinancialAccount,
        to_account: FinancialAccount,
        outgoing_tx_id: uuid.UUID,
        incoming_tx_id: uuid.UUID,
        amount: Decimal,
        currency: str,
        leg_kind: TransactionKind,
    ) -> tuple[Transaction, Transaction]:
        """Validate compatibility of two existing transaction legs before pairing."""
        out_tx = await self.tx_repo.get_by_id_for_user(
            outgoing_tx_id,
            user_id,
            include_sources=False,
            include_account=False,
        )
        if out_tx is None:
            raise NotFoundError("Outgoing transaction not found")

        in_tx = await self.tx_repo.get_by_id_for_user(
            incoming_tx_id,
            user_id,
            include_sources=False,
            include_account=False,
        )
        if in_tx is None:
            raise NotFoundError("Incoming transaction not found")

        if out_tx.account_id != from_account.id or in_tx.account_id != to_account.id:
            raise DomainValidationError(
                "Transaction leg accounts must match from_account_id and to_account_id"
            )
        if (
            out_tx.direction != TransactionDirection.DEBIT
            or in_tx.direction != TransactionDirection.CREDIT
        ):
            raise DomainValidationError(
                "Outgoing leg must be DEBIT and incoming leg must be CREDIT"
            )
        if out_tx.amount != amount or in_tx.amount != amount or out_tx.amount != in_tx.amount:
            raise DomainValidationError(
                "Outgoing and incoming transaction amounts must match the transfer amount"
            )
        if out_tx.currency != currency or in_tx.currency != currency:
            raise DomainValidationError("Transfer leg currencies must match the transfer currency")

        if (
            await self.transfer_repo.get_by_linked_transaction(out_tx.id, user_id) is not None
            or await self.transfer_repo.get_by_linked_transaction(in_tx.id, user_id) is not None
        ):
            raise ConflictError("One or both transactions are already linked to a transfer")

        out_tx.kind = leg_kind
        in_tx.kind = leg_kind
        await self.tx_repo.flush()
        return out_tx, in_tx

    async def _create_paired_legs(
        self,
        *,
        user_id: uuid.UUID,
        transfer_id: uuid.UUID,
        from_account: FinancialAccount,
        to_account: FinancialAccount,
        amount: Decimal,
        currency: str,
        occurred_at: datetime,
        leg_kind: TransactionKind,
        transfer_type: TransferType,
        notes: str | None,
    ) -> tuple[Transaction, Transaction]:
        """Atomically create paired DEBIT/CREDIT transactions and update account balances."""
        label = (
            f"Card bill payment to {to_account.name}"
            if transfer_type == TransferType.CARD_BILL_PAYMENT
            else f"Transfer from {from_account.name} to {to_account.name}"
        )
        out_tx = Transaction(
            id=uuid.uuid4(),
            user_id=user_id,
            account_id=from_account.id,
            direction=TransactionDirection.DEBIT,
            kind=leg_kind,
            amount=amount,
            currency=currency,
            occurred_at=occurred_at,
            merchant_name=to_account.name,
            description=label,
            payment_method=_default_payment_method(from_account),
            status=TransactionStatus.POSTED,
            notes=notes,
        )
        in_tx = Transaction(
            id=uuid.uuid4(),
            user_id=user_id,
            account_id=to_account.id,
            direction=TransactionDirection.CREDIT,
            kind=leg_kind,
            amount=amount,
            currency=currency,
            occurred_at=occurred_at,
            merchant_name=from_account.name,
            description=label,
            payment_method=_default_payment_method(to_account),
            status=TransactionStatus.POSTED,
            notes=notes,
        )
        await self.tx_repo.add(out_tx)
        await self.tx_repo.add(in_tx)

        out_src = TransactionSource(
            user_id=user_id,
            transaction_id=out_tx.id,
            source_type=TransactionSourceType.MANUAL_FORM,
            external_ref=f"transfer-out:{transfer_id}",
            is_primary=True,
            extracted_amount=amount,
            extracted_currency=currency,
            extracted_at=occurred_at,
            confidence=Decimal("1.000"),
        )
        in_src = TransactionSource(
            user_id=user_id,
            transaction_id=in_tx.id,
            source_type=TransactionSourceType.MANUAL_FORM,
            external_ref=f"transfer-in:{transfer_id}",
            is_primary=True,
            extracted_amount=amount,
            extracted_currency=currency,
            extracted_at=occurred_at,
            confidence=Decimal("1.000"),
        )
        await self.source_repo.add(out_src)
        await self.source_repo.add(in_src)

        _apply_balance_delta(from_account, direction=TransactionDirection.DEBIT, amount=amount)
        _apply_balance_delta(to_account, direction=TransactionDirection.CREDIT, amount=amount)
        await self.account_repo.flush()
        return out_tx, in_tx

    async def reverse_transfer(
        self,
        user: User,
        transfer_id: uuid.UUID,
        payload: TransferReverseRequest | None = None,
    ) -> TransferResponse:
        """Reverse a transfer by posting compensating legs while preserving original history."""
        transfer = await self.transfer_repo.get_by_id_for_user(
            transfer_id,
            user.id,
            include_details=True,
        )
        if transfer is None:
            raise NotFoundError("Transfer not found")
        if transfer.status == TransferStatus.REVERSED:
            raise ConflictError("Transfer has already been reversed")

        from_account = await self.account_repo.get_by_id_for_user(
            transfer.from_account_id,
            user.id,
            include_card=False,
        )
        to_account = await self.account_repo.get_by_id_for_user(
            transfer.to_account_id,
            user.id,
            include_card=False,
        )
        if from_account is None or to_account is None:
            raise NotFoundError("Linked transfer accounts not found")

        rev_at = payload.reversed_at if payload and payload.reversed_at else datetime.now(UTC)
        rev_notes = payload.notes if payload and payload.notes else None
        leg_kind = (
            TransactionKind.CARD_PAYMENT
            if transfer.transfer_type == TransferType.CARD_BILL_PAYMENT
            else TransactionKind.TRANSFER
        )

        # Compensating entries restore balances without modifying or deleting the original legs.
        rev_out_tx = Transaction(
            id=uuid.uuid4(),
            user_id=user.id,
            account_id=from_account.id,
            direction=TransactionDirection.CREDIT,
            kind=leg_kind,
            amount=transfer.amount,
            currency=transfer.currency,
            occurred_at=rev_at,
            merchant_name=to_account.name,
            description=f"Reversal of transfer {transfer.id}",
            payment_method=_default_payment_method(from_account),
            status=TransactionStatus.POSTED,
            notes=rev_notes,
        )
        rev_in_tx = Transaction(
            id=uuid.uuid4(),
            user_id=user.id,
            account_id=to_account.id,
            direction=TransactionDirection.DEBIT,
            kind=leg_kind,
            amount=transfer.amount,
            currency=transfer.currency,
            occurred_at=rev_at,
            merchant_name=from_account.name,
            description=f"Reversal of transfer {transfer.id}",
            payment_method=_default_payment_method(to_account),
            status=TransactionStatus.POSTED,
            notes=rev_notes,
        )
        await self.tx_repo.add(rev_out_tx)
        await self.tx_repo.add(rev_in_tx)

        await self.source_repo.add(
            TransactionSource(
                user_id=user.id,
                transaction_id=rev_out_tx.id,
                source_type=TransactionSourceType.MANUAL_FORM,
                external_ref=f"transfer-rev-out:{transfer.id}",
                is_primary=True,
                extracted_amount=transfer.amount,
                extracted_currency=transfer.currency,
                extracted_at=rev_at,
                confidence=Decimal("1.000"),
            )
        )
        await self.source_repo.add(
            TransactionSource(
                user_id=user.id,
                transaction_id=rev_in_tx.id,
                source_type=TransactionSourceType.MANUAL_FORM,
                external_ref=f"transfer-rev-in:{transfer.id}",
                is_primary=True,
                extracted_amount=transfer.amount,
                extracted_currency=transfer.currency,
                extracted_at=rev_at,
                confidence=Decimal("1.000"),
            )
        )

        _apply_balance_delta(
            from_account,
            direction=TransactionDirection.CREDIT,
            amount=transfer.amount,
        )
        _apply_balance_delta(
            to_account,
            direction=TransactionDirection.DEBIT,
            amount=transfer.amount,
        )

        transfer.status = TransferStatus.REVERSED
        transfer.reversed_at = rev_at
        transfer.reversal_outgoing_transaction_id = rev_out_tx.id
        transfer.reversal_incoming_transaction_id = rev_in_tx.id
        if rev_notes:
            transfer.notes = (
                f"{transfer.notes} | Reversal: {rev_notes}" if transfer.notes else rev_notes
            )

        await self.transfer_repo.flush()
        await self.transfer_repo.refresh(transfer, attribute_names=["updated_at"])
        return _serialize_transfer(transfer, from_account=from_account, to_account=to_account)

    async def list_transfers(
        self,
        user: User,
        *,
        transfer_type: TransferType | None = None,
        status: TransferStatus | None = None,
        account_id: uuid.UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> TransferListResponse:
        """List internal transfers owned by ``user``."""
        rows, total = await self.transfer_repo.list_by_user(
            user.id,
            transfer_type=transfer_type,
            status=status,
            account_id=account_id,
            limit=limit,
            offset=offset,
        )
        items = [_serialize_transfer(row) for row in rows]
        return TransferListResponse(items=items, total=total, limit=limit, offset=offset)

    async def get_transfer(
        self,
        user: User,
        transfer_id: uuid.UUID,
    ) -> TransferResponse:
        """Fetch a single Transfer owned by ``user``."""
        transfer = await self.transfer_repo.get_by_id_for_user(
            transfer_id,
            user.id,
            include_details=True,
        )
        if transfer is None:
            raise NotFoundError("Transfer not found")
        return _serialize_transfer(transfer)
