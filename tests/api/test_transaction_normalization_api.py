"""API tests for Phase 4 Batch 1 transaction normalization endpoints."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.dependencies import get_current_user
from app.api.v1.endpoints.transactions import get_transaction_normalization_service
from app.main import app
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
from app.services.transaction_normalization_service import TransactionNormalizationService


class _FakeSession:
    async def commit(self) -> None:
        return None

    async def flush(self) -> None:
        return None


class _FakeTxRepo:
    def __init__(self, txs: dict[uuid.UUID, Transaction]) -> None:
        self.txs = txs

    async def get_by_id_for_user(
        self,
        transaction_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_sources: bool = True,
        include_account: bool = True,
    ) -> Transaction | None:
        _ = include_sources, include_account
        tx = self.txs.get(transaction_id)
        return tx if tx is not None and tx.user_id == user_id else None

    async def flush(self) -> None:
        return None

    async def refresh(self, instance: Any, *, attribute_names: Any = None) -> Any:
        _ = attribute_names
        return instance


class _FakeRawRepo:
    def __init__(self, records: dict[uuid.UUID, RawFinancialRecord]) -> None:
        self.records = records

    async def get_by_id_for_user(
        self,
        record_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_attachments: bool = True,
    ) -> RawFinancialRecord | None:
        _ = include_attachments
        rec = self.records.get(record_id)
        return rec if rec is not None and rec.user_id == user_id else None


@pytest.mark.asyncio
async def test_transaction_normalization_api_endpoints() -> None:
    user = User(id=uuid.uuid4(), email="norm@example.com", full_name="Norm User", is_active=True)
    other_user = User(id=uuid.uuid4(), email="other@example.com", full_name="Other", is_active=True)
    now = datetime(2026, 3, 20, 12, 0, tzinfo=UTC)

    tx_id = uuid.uuid4()
    raw_desc = "UPI/DR/412345678901/SWIGGY/HDFC/swiggy@okicici Card xx1234"
    source = TransactionSource(
        id=uuid.uuid4(),
        user_id=user.id,
        transaction_id=tx_id,
        source_type=TransactionSourceType.GMAIL_EMAIL,
        external_ref="gmail:norm-1",
        is_primary=True,
        created_at=now,
        updated_at=now,
    )
    tx = Transaction(
        id=tx_id,
        user_id=user.id,
        account_id=uuid.uuid4(),
        direction=TransactionDirection.DEBIT,
        kind=TransactionKind.EXPENSE,
        amount=Decimal("480.00"),
        currency="INR",
        occurred_at=now,
        merchant_name="SWIGGY*BANGALORE",
        description=raw_desc,
        payment_method=PaymentMethod.UPI,
        status=TransactionStatus.POSTED,
        created_at=now,
        updated_at=now,
    )
    tx.account = None  # type: ignore[assignment]
    tx.sources = [source]

    other_record = RawFinancialRecord(
        id=uuid.uuid4(),
        user_id=other_user.id,
        source_type=RawSourceType.GMAIL,
        source_record_id="other-msg",
        sender="alerts@bank.com",
        subject="Alert",
        received_at=now,
        content_hash="a" * 64,
        classification=EmailClassification.BANK_ALERT,
        processing_status=RecordProcessingStatus.EXTRACTED,
        created_at=now,
        updated_at=now,
    )
    user_record = RawFinancialRecord(
        id=uuid.uuid4(),
        user_id=user.id,
        source_type=RawSourceType.GMAIL,
        source_record_id="user-msg",
        sender="alerts@hdfcbank.net",
        subject="UPI Alert",
        received_at=now,
        raw_content="Rs. 799.00 debited via UPI Ref No 998877665544 at RAZORPAY*ZOMATO",
        content_hash="b" * 64,
        classification=EmailClassification.UPI_ALERT,
        processing_status=RecordProcessingStatus.EXTRACTED,
        extracted_payload={
            "amount": "799.00",
            "currency": "rs",
            "direction": "debit",
            "merchant_name": "RAZORPAY*ZOMATO",
            "payment_method": "upi",
        },
        created_at=now,
        updated_at=now,
    )

    session: Any = _FakeSession()
    norm_svc = TransactionNormalizationService(session)
    fake_tx_repo: Any = _FakeTxRepo({tx.id: tx})
    fake_raw_repo: Any = _FakeRawRepo(
        {user_record.id: user_record, other_record.id: other_record}
    )
    norm_svc.tx_repo = fake_tx_repo
    norm_svc.raw_record_repo = fake_raw_repo

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_transaction_normalization_service] = lambda: norm_svc

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            # 1. Stateless normalize endpoint
            preview_resp = await client.post(
                "/api/v1/transactions/normalize",
                json={
                    "description": "POS 4111XXXXXXXX1234 AMZN MKTP IN*R8492A UTR: HDFC11223344",
                    "merchant_name": "AMZN MKTP IN*R8492A",
                    "amount": "₹2,499.50",
                    "currency": "₹",
                    "occurred_at": "18-03-2026",
                    "direction": "dr",
                    "payment_method": "cc",
                },
            )
            assert preview_resp.status_code == 200
            preview = preview_resp.json()
            assert preview["cleaned_merchant_name"] == "Amazon"
            assert preview["currency"] == "INR"
            assert preview["amount"] == "2499.50"
            assert preview["direction"] == "debit"
            assert preview["payment_method"] == "credit_card"
            assert preview["reference_number"] == "HDFC11223344"
            assert "AMZN MKTP" in preview["original_description"]

            # 2. Normalize stored RawFinancialRecord + tenant isolation check
            rec_resp = await client.post(
                f"/api/v1/transactions/normalize-record/{user_record.id}"
            )
            assert rec_resp.status_code == 200
            rec_body = rec_resp.json()
            assert rec_body["cleaned_merchant_name"] == "Zomato"
            assert rec_body["reference_number"] == "998877665544"
            assert rec_body["currency"] == "INR"

            other_resp = await client.post(
                f"/api/v1/transactions/normalize-record/{other_record.id}"
            )
            assert other_resp.status_code == 404

            # 3. Normalize existing stored Transaction while preserving original description
            apply_resp = await client.post(
                f"/api/v1/transactions/{tx_id}/normalize",
                json={"preserve_original_in_notes": True, "update_primary_source_reference": True},
            )
            assert apply_resp.status_code == 200
            updated = apply_resp.json()
            assert updated["merchant_name"] == "Swiggy"
            assert updated["description"] == "UPI payment to Swiggy"
            assert raw_desc in updated["notes"]
            assert updated["sources"][0]["raw_text"] == raw_desc
            assert updated["sources"][0]["reference_number"] == "412345678901"
            assert updated["sources"][0]["extracted_account_hint"] == "1234"
    finally:
        app.dependency_overrides.clear()
