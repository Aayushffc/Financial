"""Compatibility re-export of TransactionNormalizationService under ingestion."""

from app.services.transaction_normalization_service import (
    TransactionNormalizationService,
    clean_merchant_name,
    extract_account_hint,
    extract_reference_number,
    normalize_amount,
    normalize_currency,
    normalize_datetime,
    normalize_description,
    normalize_transaction_data,
    standardize_direction,
    standardize_kind,
    standardize_payment_method,
)

__all__ = [
    "TransactionNormalizationService",
    "clean_merchant_name",
    "extract_account_hint",
    "extract_reference_number",
    "normalize_amount",
    "normalize_currency",
    "normalize_datetime",
    "normalize_description",
    "normalize_transaction_data",
    "standardize_direction",
    "standardize_kind",
    "standardize_payment_method",
]
