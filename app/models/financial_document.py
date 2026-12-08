"""FinancialDocument and DocumentChunk ORM models for RAG document intelligence."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.config import settings
from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, enum_values

if TYPE_CHECKING:
    from app.models.financial_account import FinancialAccount
    from app.models.raw_financial_record import RawFinancialRecord
    from app.models.statement import Statement
    from app.models.user import User


class FinancialDocumentType(StrEnum):
    """Semantic classification of unstructured financial documents."""

    BANK_STATEMENT = "bank_statement"
    CREDIT_CARD_STATEMENT = "credit_card_statement"
    INVOICE = "invoice"
    RECEIPT = "receipt"
    FINANCIAL_EMAIL = "financial_email"
    SUBSCRIPTION_NOTICE = "subscription_notice"
    BANK_NOTICE = "bank_notice"
    FEE_EXPLANATION = "fee_explanation"
    TAX_DOCUMENT = "tax_document"
    OTHER = "other"


class DocumentSourceOrigin(StrEnum):
    """Channel from which document text was extracted."""

    GMAIL_EMAIL = "gmail_email"
    STATEMENT_PDF = "statement_pdf"
    UPLOADED_PDF = "uploaded_pdf"
    MANUAL_TEXT = "manual_text"


class DocumentIndexingStatus(StrEnum):
    """Lifecycle stage of document chunking and vector indexing."""

    PENDING = "pending"
    CHUNKED = "chunked"
    EMBEDDED = "embedded"
    SKIPPED = "skipped"
    FAILED = "failed"


class FinancialDocument(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Cleaned, traceable unstructured financial document prepared for chunking & RAG."""

    __tablename__ = "financial_documents"
    __table_args__ = (
        UniqueConstraint("id", "user_id", name="uq_financial_documents_id_user_id"),
        UniqueConstraint("user_id", "source_ref", name="uq_financial_documents_user_source_ref"),
        ForeignKeyConstraint(
            ["account_id", "user_id"],
            ["financial_accounts.id", "financial_accounts.user_id"],
            name="fk_financial_documents_account_user",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["statement_id", "user_id"],
            ["statements.id", "statements.user_id"],
            name="fk_financial_documents_statement_user",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["raw_financial_record_id", "user_id"],
            ["raw_financial_records.id", "raw_financial_records.user_id"],
            name="fk_financial_documents_raw_record_user",
            ondelete="SET NULL",
        ),
        CheckConstraint("chunk_count >= 0", name="financial_documents_chunk_count_non_negative"),
        CheckConstraint(
            "page_count IS NULL OR page_count >= 1",
            name="financial_documents_page_count_positive",
        ),
        Index("ix_financial_documents_user_type", "user_id", "document_type"),
        Index("ix_financial_documents_user_date", "user_id", "document_date"),
        Index("ix_financial_documents_user_status", "user_id", "indexing_status"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    account_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
        index=True,
    )
    statement_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
        index=True,
    )
    raw_financial_record_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
        index=True,
    )
    document_type: Mapped[FinancialDocumentType] = mapped_column(
        Enum(
            FinancialDocumentType,
            native_enum=False,
            length=40,
            values_callable=enum_values,
        ),
        nullable=False,
        index=True,
    )
    source_origin: Mapped[DocumentSourceOrigin] = mapped_column(
        Enum(
            DocumentSourceOrigin,
            native_enum=False,
            length=32,
            values_callable=enum_values,
        ),
        nullable=False,
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    document_date: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    source_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    clean_text: Mapped[str] = mapped_column(Text, nullable=False)
    page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    indexing_status: Mapped[DocumentIndexingStatus] = mapped_column(
        Enum(
            DocumentIndexingStatus,
            native_enum=False,
            length=24,
            values_callable=enum_values,
        ),
        nullable=False,
        default=DocumentIndexingStatus.PENDING,
        server_default=DocumentIndexingStatus.PENDING.value,
        index=True,
    )
    embedding_model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    embedding_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    chunk_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    doc_metadata: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"),
        nullable=False,
        default=dict,
    )

    user: Mapped["User"] = relationship(overlaps="account,statement,raw_record,chunks")
    account: Mapped["FinancialAccount | None"] = relationship(
        overlaps="user,statement,raw_record,chunks",
    )
    statement: Mapped["Statement | None"] = relationship(
        overlaps="user,account,raw_record,chunks",
    )
    raw_record: Mapped["RawFinancialRecord | None"] = relationship(
        overlaps="user,account,statement,chunks",
    )
    chunks: Mapped[list["DocumentChunk"]] = relationship(
        back_populates="document",
        cascade="all, delete-orphan",
        overlaps="user",
    )


class DocumentChunk(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Section-aware document chunk with pgvector embedding and PostgreSQL FTS index."""

    __tablename__ = "document_chunks"
    __table_args__ = (
        UniqueConstraint("document_id", "chunk_index", name="uq_document_chunks_doc_idx"),
        ForeignKeyConstraint(
            ["document_id", "user_id"],
            ["financial_documents.id", "financial_documents.user_id"],
            name="fk_document_chunks_doc_user",
            ondelete="CASCADE",
        ),
        CheckConstraint("chunk_index >= 0", name="document_chunks_index_non_negative"),
        CheckConstraint("token_count >= 0", name="document_chunks_token_count_non_negative"),
        CheckConstraint(
            "page_number IS NULL OR page_number >= 1",
            name="document_chunks_page_number_positive",
        ),
        Index("ix_document_chunks_user_doc", "user_id", "document_id"),
        Index("ix_document_chunks_user_section", "user_id", "section_type"),
        Index(
            "ix_document_chunks_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
        Index(
            "ix_document_chunks_fts",
            text("to_tsvector('english', chunk_text)"),
            postgresql_using="gin",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        nullable=False,
        index=True,
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    section_type: Mapped[str] = mapped_column(String(64), nullable=False)
    page_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    chunk_text: Mapped[str] = mapped_column(Text, nullable=False)
    token_count: Mapped[int] = mapped_column(Integer, nullable=False)
    chunk_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    chunk_metadata: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"),
        nullable=False,
        default=dict,
    )
    embedding: Mapped[Any] = mapped_column(
        Vector(settings.EMBEDDING_DIMENSIONS),
        nullable=True,
    )

    user: Mapped["User"] = relationship(overlaps="document,chunks")
    document: Mapped["FinancialDocument"] = relationship(
        back_populates="chunks",
        overlaps="user",
    )
