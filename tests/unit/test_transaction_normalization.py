"""Unit tests for Phase 4 Batch 1 transaction normalization rules."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.core.exceptions import DomainValidationError
from app.models.transaction import PaymentMethod, TransactionDirection, TransactionKind
from app.schemas.normalization import TransactionNormalizeRequest
from app.services.transaction_normalization_service import (
    clean_merchant_name,
    extract_account_hint,
    extract_reference_number,
    normalize_amount,
    normalize_currency,
    normalize_datetime,
    normalize_transaction_data,
)


class TestCurrencyAmountAndDateNormalization:
    """Validate currency, formatted amount, and UTC timestamp normalization."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("₹", "INR"),
            ("Rs.", "INR"),
            ("inr", "INR"),
            ("$", "USD"),
            ("us$", "USD"),
            ("€", "EUR"),
            ("£", "GBP"),
        ],
    )
    def test_currency_normalization(self, raw: str, expected: str) -> None:
        assert normalize_currency(raw) == expected

    def test_amount_normalization_handles_indian_comma_formatting(self) -> None:
        assert normalize_amount("₹1,23,456.7") == Decimal("123456.70")
        assert normalize_amount("Rs. 450/-") == Decimal("450.00")
        with pytest.raises(DomainValidationError):
            normalize_amount("0.00")

    def test_datetime_normalization_to_utc(self) -> None:
        ist_dt = normalize_datetime("2026-03-10T18:30:00+05:30")
        assert ist_dt == datetime(2026, 3, 10, 13, 0, tzinfo=UTC)

        parsed_dmy = normalize_datetime("10-Mar-2026")
        assert parsed_dmy == datetime(2026, 3, 10, 0, 0, tzinfo=UTC)

        with pytest.raises(DomainValidationError):
            normalize_datetime("not-a-date")


class TestMerchantDescriptionAndReferenceExtraction:
    """Validate noisy merchant cleaning, reference extraction, and original text preservation."""

    @pytest.mark.parametrize(
        ("raw_merchant", "expected"),
        [
            ("AMZN MKTP IN*R8492A", "Amazon"),
            ("RAZORPAY*ZOMATO BANGALORE", "Zomato"),
            ("STARBUCKS COFFEE #0421", "Starbucks Coffee"),
            ("NETFLIX.COM*123456", "Netflix"),
            ("POS 4111XXXXXXXX1234 SWIGGY MUMBAI", "Swiggy"),
        ],
    )
    def test_clean_merchant_name(self, raw_merchant: str, expected: str) -> None:
        assert clean_merchant_name(raw_merchant) == expected

    def test_extract_reference_and_account_hint_without_false_positives(self) -> None:
        assert (
            extract_reference_number("UPI/DR/412345678901/SWIGGY/HDFC/swiggy@okicici")
            == "412345678901"
        )
        assert (
            extract_reference_number("Refund processed UTR: HDFC0011223344 for order")
            == "HDFC0011223344"
        )
        assert extract_reference_number("Paid via UPI towards Starbucks") is None
        assert extract_account_hint("Debited from Card xx4422 at Amazon") == "4422"

    def test_normalize_upi_transaction_preserves_original_description(self) -> None:
        raw_desc = "UPI/DR/412345678901/SWIGGY/HDFC/swiggy@okicici"
        result = normalize_transaction_data(
            TransactionNormalizeRequest(
                description=raw_desc,
                amount="₹540.00",
                currency="rs.",
                occurred_at="15/03/2026",
            )
        )
        assert result.original_description == raw_desc
        assert result.normalized_description == "UPI payment to Swiggy"
        assert result.cleaned_merchant_name == "Swiggy"
        assert result.amount == Decimal("540.00")
        assert result.currency == "INR"
        assert result.direction == TransactionDirection.DEBIT
        assert result.kind == TransactionKind.EXPENSE
        assert result.payment_method == PaymentMethod.UPI
        assert result.reference_number == "412345678901"
        assert result.occurred_at == datetime(2026, 3, 15, 0, 0, tzinfo=UTC)

    def test_normalize_salary_neft_credit(self) -> None:
        raw_desc = "NEFT-CR-HDFCN20260310998877-ACME TECH PVT LTD-SALARY"
        result = normalize_transaction_data(
            TransactionNormalizeRequest(
                description=raw_desc,
                amount="95000",
                occurred_at="2026-03-31",
            )
        )
        assert result.original_description == raw_desc
        assert result.direction == TransactionDirection.CREDIT
        assert result.kind == TransactionKind.INCOME
        assert result.payment_method == PaymentMethod.BANK_TRANSFER
        assert result.cleaned_merchant_name == "Acme Tech Pvt Ltd"
        assert result.reference_number == "HDFCN20260310998877"
        assert "Salary" in result.normalized_description

    def test_normalize_refund_transaction(self) -> None:
        raw_desc = "Refund from AMZN MKTP IN*R8492A via Card xx9988 UTR: AXIS00887766"
        result = normalize_transaction_data(
            TransactionNormalizeRequest(
                description=raw_desc,
                merchant_name="AMZN MKTP IN*R8492A",
                amount="1299.00",
                currency="$",
            )
        )
        assert result.original_description == raw_desc
        assert result.cleaned_merchant_name == "Amazon"
        assert result.currency == "USD"
        assert result.direction == TransactionDirection.CREDIT
        assert result.kind == TransactionKind.REFUND
        assert result.reference_number == "AXIS00887766"
        assert result.account_hint == "9988"
