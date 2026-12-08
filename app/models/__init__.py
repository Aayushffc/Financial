"""SQLAlchemy ORM model registry."""

from app.models.conversation import AssistantConversation, AssistantMessage, MessageRole
from app.models.credit_card import CardNetwork, CreditCard
from app.models.email_attachment import AttachmentProcessingStatus, EmailAttachment
from app.models.email_sync import EmailSync
from app.models.financial_account import AccountType, FinancialAccount
from app.models.financial_connection import (
    ConnectionProvider,
    ConnectionStatus,
    FinancialConnection,
)
from app.models.financial_document import (
    DocumentChunk,
    DocumentIndexingStatus,
    DocumentSourceOrigin,
    FinancialDocument,
    FinancialDocumentType,
)
from app.models.ingestion_job import IngestionJob, IngestionJobStatus, IngestionJobType
from app.models.merchant import Merchant, MerchantAlias
from app.models.oauth_credential import OAuthCredential
from app.models.raw_financial_record import (
    EmailClassification,
    RawFinancialRecord,
    RawSourceType,
    RecordProcessingStatus,
)
from app.models.scheduled_spend import (
    RecurrenceFrequency,
    RecurringPatternKind,
    ScheduledSpend,
)
from app.models.statement import (
    Statement,
    StatementProcessingStatus,
    StatementType,
)
from app.models.transaction import (
    MealContext,
    PaymentMethod,
    Transaction,
    TransactionDirection,
    TransactionKind,
    TransactionStatus,
)
from app.models.transaction_match import MatchStatus, TransactionMatch
from app.models.transaction_source import TransactionSource, TransactionSourceType
from app.models.transfer import Transfer, TransferStatus, TransferType
from app.models.user import User

__all__ = [
    "AccountType",
    "AssistantConversation",
    "AssistantMessage",
    "AttachmentProcessingStatus",
    "CardNetwork",
    "ConnectionProvider",
    "ConnectionStatus",
    "CreditCard",
    "DocumentChunk",
    "DocumentIndexingStatus",
    "DocumentSourceOrigin",
    "EmailAttachment",
    "EmailClassification",
    "EmailSync",
    "FinancialAccount",
    "FinancialConnection",
    "FinancialDocument",
    "FinancialDocumentType",
    "IngestionJob",
    "IngestionJobStatus",
    "IngestionJobType",
    "MatchStatus",
    "MealContext",
    "Merchant",
    "MerchantAlias",
    "MessageRole",
    "OAuthCredential",
    "PaymentMethod",
    "RawFinancialRecord",
    "RawSourceType",
    "RecordProcessingStatus",
    "RecurrenceFrequency",
    "RecurringPatternKind",
    "ScheduledSpend",
    "Statement",
    "StatementProcessingStatus",
    "StatementType",
    "Transaction",
    "TransactionDirection",
    "TransactionKind",
    "TransactionMatch",
    "TransactionSource",
    "TransactionSourceType",
    "TransactionStatus",
    "Transfer",
    "TransferStatus",
    "TransferType",
    "User",
]
