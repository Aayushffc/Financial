"""Unit tests for Batch 2 schemas, merchant similarity, and statement closing math."""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.models.statement import StatementType
from app.schemas.statement import StatementCreate
from app.schemas.transfer import TransferCreate
from app.services.statement_service import _compute_expected_closing
from app.services.transaction_match_service import compute_merchant_similarity


class TestStatementHelpers:
    """Validate statement hash normalization, period checks, and balance math."""

    def test_statement_rejects_bad_hash_and_inverted_period(self) -> None:
        with pytest.raises(ValidationError):
            StatementCreate(
                account_id=uuid.uuid4(),
                statement_type=StatementType.BANK,
                file_name="stmt.pdf",
                file_hash="not-a-sha256",
            )

        with pytest.raises(ValidationError):
            StatementCreate(
                account_id=uuid.uuid4(),
                statement_type=StatementType.BANK,
                file_name="stmt.pdf",
                file_hash="a" * 64,
                statement_period_start=date(2026, 3, 31),
                statement_period_end=date(2026, 3, 1),
            )

    def test_expected_closing_uses_asset_vs_liability_sign_rules(self) -> None:
        bank_closing = _compute_expected_closing(
            statement_type=StatementType.BANK,
            opening=Decimal("50000.00"),
            debits=Decimal("12000.00"),
            credits=Decimal("30000.00"),
        )
        assert bank_closing == Decimal("68000.00")

        card_closing = _compute_expected_closing(
            statement_type=StatementType.CREDIT_CARD,
            opening=Decimal("10000.00"),
            debits=Decimal("8500.00"),
            credits=Decimal("10000.00"),
        )
        assert card_closing == Decimal("8500.00")


class TestTransferSchemaValidation:
    """Validate distinct accounts and paired-leg rules on TransferCreate."""

    def test_rejects_same_account_and_half_specified_legs(self) -> None:
        acc_id = uuid.uuid4()
        with pytest.raises(ValidationError):
            TransferCreate(
                from_account_id=acc_id,
                to_account_id=acc_id,
                amount=Decimal("1000.00"),
                occurred_at=datetime.now(UTC),
            )

        with pytest.raises(ValidationError):
            TransferCreate(
                from_account_id=uuid.uuid4(),
                to_account_id=uuid.uuid4(),
                amount=Decimal("1000.00"),
                occurred_at=datetime.now(UTC),
                outgoing_transaction_id=uuid.uuid4(),
            )


class TestMerchantSimilarity:
    """Ensure compatible merchants match strongly while distinct merchants stay low."""

    def test_compatible_and_conflicting_merchants(self) -> None:
        sim_same = compute_merchant_similarity("Amazon", "AMAZON SELLER SERVICES PVT LTD")
        assert sim_same is not None and sim_same >= 0.9

        sim_diff = compute_merchant_similarity("Swiggy", "Uber")
        assert sim_diff is not None and sim_diff < 0.3

        sim_zomato = compute_merchant_similarity("Amazon", "Zomato")
        assert sim_zomato == 0.0

        assert compute_merchant_similarity("Amazon", None) is None
