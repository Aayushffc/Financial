"""Repository package exports."""

from app.repositories.account_repository import FinancialAccountRepository
from app.repositories.base import BaseRepository
from app.repositories.conversation_repository import AssistantConversationRepository
from app.repositories.credit_card_repository import CreditCardRepository
from app.repositories.email_attachment_repository import EmailAttachmentRepository
from app.repositories.email_sync_repository import EmailSyncRepository
from app.repositories.financial_connection_repository import FinancialConnectionRepository
from app.repositories.financial_document_repository import (
    DocumentChunkRepository,
    FinancialDocumentRepository,
)
from app.repositories.ingestion_job_repository import IngestionJobRepository
from app.repositories.merchant_repository import MerchantAliasRepository, MerchantRepository
from app.repositories.oauth_credential_repository import OAuthCredentialRepository
from app.repositories.raw_financial_record_repository import RawFinancialRecordRepository
from app.repositories.scheduled_spend_repository import ScheduledSpendRepository
from app.repositories.statement_repository import StatementRepository
from app.repositories.transaction_match_repository import TransactionMatchRepository
from app.repositories.transaction_repository import (
    TransactionRepository,
    TransactionSourceRepository,
)
from app.repositories.transfer_repository import TransferRepository
from app.repositories.user_repository import UserRepository

__all__ = [
    "AssistantConversationRepository",
    "BaseRepository",
    "CreditCardRepository",
    "DocumentChunkRepository",
    "EmailAttachmentRepository",
    "EmailSyncRepository",
    "FinancialAccountRepository",
    "FinancialConnectionRepository",
    "FinancialDocumentRepository",
    "IngestionJobRepository",
    "MerchantAliasRepository",
    "MerchantRepository",
    "OAuthCredentialRepository",
    "RawFinancialRecordRepository",
    "ScheduledSpendRepository",
    "StatementRepository",
    "TransactionMatchRepository",
    "TransactionRepository",
    "TransactionSourceRepository",
    "TransferRepository",
    "UserRepository",
]
