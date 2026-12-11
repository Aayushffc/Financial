"""End-to-end Statement-First Import Service: auto-detect account, normalize, validate & commit."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import uuid
from datetime import UTC, date, datetime, time
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DomainValidationError, NotFoundError
from app.models.credit_card import CardNetwork, CreditCard
from app.models.email_attachment import AttachmentProcessingStatus, EmailAttachment
from app.models.financial_account import AccountType, FinancialAccount
from app.models.financial_document import DocumentSourceOrigin, FinancialDocumentType
from app.models.ingestion_job import IngestionJob, IngestionJobStatus, IngestionJobType
from app.models.statement import StatementProcessingStatus, StatementType
from app.models.transaction import (
    PaymentMethod,
    Transaction,
    TransactionDirection,
    TransactionKind,
    TransactionStatus,
)
from app.models.transaction_match import MatchStatus, TransactionMatch
from app.models.transaction_source import TransactionSource, TransactionSourceType
from app.models.user import User
from app.repositories.account_repository import FinancialAccountRepository
from app.repositories.credit_card_repository import CreditCardRepository
from app.repositories.ingestion_job_repository import IngestionJobRepository
from app.repositories.statement_repository import StatementRepository
from app.repositories.transaction_match_repository import TransactionMatchRepository
from app.repositories.transaction_repository import (
    TransactionRepository,
    TransactionSourceRepository,
)
from app.schemas.categorization import TransactionCategorizeRequest
from app.schemas.merchant import MerchantResolveRequest
from app.schemas.normalization import TransactionNormalizeRequest
from app.schemas.statement import (
    StatementCreate,
    StatementDetectedAccount,
    StatementImportCommitRequest,
    StatementImportCommitResponse,
    StatementImportJobQueuedResponse,
    StatementImportJobStatusResponse,
    StatementImportPreviewRequest,
    StatementImportPreviewResponse,
    StatementPreviewAttachmentRequest,
    StatementPreviewLine,
    StatementValidationSummary,
)
from app.services.merchant_service import MerchantService
from app.services.statement_parser_service import (
    ParsedStatementLine,
    ParsedStatementMetadata,
    ParsedStatementResult,
    parse_statement_file,
)
from app.services.statement_service import StatementService, _serialize_statement
from app.services.transaction_categorization_service import TransactionCategorizationService
from app.services.transaction_match_service import compute_merchant_similarity
from app.services.transaction_normalization_service import normalize_transaction_data
from app.services.transaction_service import _apply_account_balance_delta

_DIGITS_RE = re.compile(r"\d+")
_CARD_BILL_MERCHANT_RE = re.compile(
    r"\b(?:cred\s*club|cred\.club|bbps|visa\s+bill|credit\s+card\s+bill|"
    r"card\s+bill\s+payment|amex\s+payment|sbi\s+card\s+payment)\b",
    re.I,
)
_INVESTMENT_TRANSFER_RE = re.compile(
    r"\b(?:iccl\s*-?\s*mutual|mutual\s+funds|indian\s+clear|groww\s+invest|zerodha|"
    r"kuvera|coin\s+by\s+zerodha|mfss)\b",
    re.I,
)


def _last4_from_account(account: FinancialAccount) -> str | None:
    if account.credit_card is not None and account.credit_card.last_four_digits:
        return account.credit_card.last_four_digits
    for raw in (account.masked_number, account.name):
        if not raw:
            continue
        digits = "".join(str(m) for m in _DIGITS_RE.findall(raw))
        if len(digits) >= 4:
            return digits[-4:]
    return None


def _suggest_account_name(meta: ParsedStatementMetadata, file_name: str) -> str:
    inst = meta.institution or "Account"
    last4 = meta.last_four_digits
    if meta.statement_type == StatementType.CREDIT_CARD:
        return f"{inst} Card •••• {last4}" if last4 else f"{inst} Credit Card"
    if last4:
        return f"{inst} XX{last4}"
    base = re.sub(r"\.[a-z0-9]+$", "", file_name.strip(), flags=re.I)[:40]
    return f"{inst} ({base})" if meta.institution else base or "Bank Account"


def _match_existing_account(
    accounts: list[FinancialAccount],
    meta: ParsedStatementMetadata,
    explicit_account_id: uuid.UUID | None,
) -> FinancialAccount | None:
    if explicit_account_id is not None:
        for acc in accounts:
            if acc.id == explicit_account_id:
                return acc
        return None

    target_type = (
        AccountType.CREDIT_CARD
        if meta.statement_type == StatementType.CREDIT_CARD
        else AccountType.BANK
    )
    inst_low = (meta.institution or "").lower()
    last4 = meta.last_four_digits

    best_score = 0
    best_acc: FinancialAccount | None = None
    for acc in accounts:
        if not acc.is_active:
            continue
        score = 0
        acc_last4 = _last4_from_account(acc)
        if last4 and acc_last4 == last4:
            score += 60
        elif last4:
            # Avoid silently colliding distinct accounts with different last-4 digits
            if acc_last4 and acc_last4 != last4:
                continue

        if acc.account_type == target_type:
            score += 20
        elif acc.account_type == AccountType.CREDIT_CARD or target_type == AccountType.CREDIT_CARD:
            # Never cross-link bank statement onto credit card or vice versa
            continue

        acc_inst = (acc.institution or acc.name or "").lower()
        if inst_low and acc_inst and (inst_low in acc_inst or acc_inst in inst_low):
            score += 25
        elif inst_low and any(tok in acc_inst for tok in inst_low.split()[:1] if len(tok) >= 4):
            score += 15

        if score > best_score:
            best_score = score
            best_acc = acc

    # Require confident match (>= 60 e.g. last4 match, or explicit exact single bank match >= 45)
    return best_acc if best_score >= 45 else None


def _is_self_transfer(
    *,
    description: str,
    merchant_hint: str | None,
    holder_name: str | None,
    user_name: str | None,
    other_account_last4s: set[str],
) -> bool:
    combined = f"{merchant_hint or ''} {description}".lower()
    # Explicit own-account transfer markers
    if re.search(r"\bself\s+transfer\b", combined):
        return True
    # Counterparty contains user name + own bank/UPI self transfer cues
    for candidate_name in (holder_name, user_name):
        if not candidate_name:
            continue
        tokens = [t.lower() for t in candidate_name.split() if len(t) >= 3]
        if len(tokens) >= 2 and all(tok in combined for tok in tokens[:2]):
            if re.search(r"\b(?:upi|imps|neft|inft|paid\s+via\s+cre)\b", combined):
                return True
        elif len(tokens) == 1 and len(tokens[0]) >= 5 and tokens[0] in combined:
            if any(last4 in combined for last4 in other_account_last4s if len(last4) == 4):
                return True
    return False


def _validate_statement_math(
    *,
    meta: ParsedStatementMetadata,
    lines: list[ParsedStatementLine],
    warnings: list[str],
) -> tuple[str, Decimal | None, Decimal | None, int]:
    """Verify opening+credits-debits==closing and row-to-row balance continuity."""
    total_debits = meta.total_debits or Decimal("0.00")
    total_credits = meta.total_credits or Decimal("0.00")

    # Running balance continuity checks across adjacent rows that have balances
    running_mismatches = 0
    prev_bal = meta.opening_balance
    for ln in lines:
        if ln.balance is not None and prev_bal is not None:
            expected = (
                prev_bal + ln.amount
                if ln.direction == TransactionDirection.CREDIT
                else prev_bal - ln.amount
            )
            if abs(expected - ln.balance) > Decimal("0.05"):
                running_mismatches += 1
        if ln.balance is not None:
            prev_bal = ln.balance

    if running_mismatches > 0:
        warnings.append(
            f"{running_mismatches} row(s) had slight running-balance continuity differences; "
            "review preview rows before confirming."
        )

    computed_closing: Decimal | None = None
    discrepancy: Decimal | None = None
    status = "unverified"
    if meta.opening_balance is not None:
        if meta.statement_type == StatementType.CREDIT_CARD:
            computed_closing = (meta.opening_balance + total_debits - total_credits).quantize(
                Decimal("0.01")
            )
        else:
            computed_closing = (meta.opening_balance + total_credits - total_debits).quantize(
                Decimal("0.01")
            )
        if meta.closing_balance is not None:
            discrepancy = (computed_closing - meta.closing_balance).quantize(Decimal("0.01"))
            status = "balanced" if abs(discrepancy) <= Decimal("0.05") else "discrepancy"
            if status == "discrepancy":
                warnings.append(
                    f"Computed closing balance ({computed_closing}) differs from stated closing "
                    f"({meta.closing_balance}) by {discrepancy}."
                )

    return status, computed_closing, discrepancy, running_mismatches


def _day_midday_utc(d: date) -> datetime:
    return datetime.combine(d, time(12, 0, 0), tzinfo=UTC)


def _day_end_utc(d: date) -> datetime:
    return datetime.combine(d, time(23, 59, 59), tzinfo=UTC)


def _is_generic_statement_text(text: str) -> bool:
    low = text.lower()
    return any(
        tok in low
        for tok in (
            "statement transaction",
            "upi/",
            "neft/",
            "imps/",
            "inf/inft/",
            "recd:imps/",
        )
    )


class StatementImportService:
    """Statement-first preview, validation, account upsert, and ledger reconciliation."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.statement_repo = StatementRepository(session)
        self.statement_service = StatementService(session)
        self.account_repo = FinancialAccountRepository(session)
        self.card_repo = CreditCardRepository(session)
        self.job_repo = IngestionJobRepository(session)
        self.tx_repo = TransactionRepository(session)
        self.source_repo = TransactionSourceRepository(session)
        self.match_repo = TransactionMatchRepository(session)
        self.merchant_service = MerchantService(session)
        self.categorization_service = TransactionCategorizationService(session)

    async def preview_import(
        self,
        user: User,
        payload: StatementImportPreviewRequest,
    ) -> StatementImportPreviewResponse:
        """Parse an uploaded CSV or PDF statement, detect account & validate without writing DB."""
        try:
            file_bytes = base64.b64decode(payload.content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise DomainValidationError("content_base64 must be valid base64 data") from exc

        if not file_bytes:
            raise DomainValidationError("Uploaded statement file cannot be empty.")

        parsed: ParsedStatementResult = await parse_statement_file(
            file_bytes,
            file_name=payload.file_name,
            password=payload.password,
            use_llm=payload.use_llm,
        )

        # Prompt user cleanly when PDF is locked or password is incorrect
        if parsed.requires_password:
            return StatementImportPreviewResponse(
                status="password_required",
                is_password_protected=True,
                invalid_password=parsed.invalid_password,
                error_message=parsed.error_message,
                file_name=payload.file_name,
                file_format=parsed.file_format,
                file_hash=parsed.file_hash,
                parsed_by=parsed.parsed_by,
                page_count=parsed.page_count,
                statement_type=parsed.metadata.statement_type,
            )

        existing_stmt = await self.statement_repo.get_by_user_file_hash(user.id, parsed.file_hash)
        accounts = await self.account_repo.list_by_user(
            user.id,
            active_only=False,
            include_card=True,
        )
        matched_account = _match_existing_account(accounts, parsed.metadata, payload.account_id)
        if payload.account_id is not None and matched_account is None:
            raise NotFoundError("Selected financial account not found")

        other_last4s = {
            last4
            for acc in accounts
            if (last4 := _last4_from_account(acc)) is not None
            and (matched_account is None or acc.id != matched_account.id)
        }
        detected_acc = StatementDetectedAccount(
            matched_account_id=matched_account.id if matched_account else None,
            matched_account_name=matched_account.name if matched_account else None,
            action="use_existing" if matched_account else "create_new",
            suggested_name=(
                matched_account.name
                if matched_account
                else _suggest_account_name(parsed.metadata, payload.file_name)
            ),
            account_type=(
                matched_account.account_type
                if matched_account
                else (
                    AccountType.CREDIT_CARD
                    if parsed.metadata.statement_type == StatementType.CREDIT_CARD
                    else AccountType.BANK
                )
            ),
            institution=parsed.metadata.institution
            or (matched_account.institution if matched_account else None),
            masked_number=parsed.metadata.masked_number
            or (matched_account.masked_number if matched_account else None),
            last_four_digits=parsed.metadata.last_four_digits
            or (_last4_from_account(matched_account) if matched_account else None),
            currency=parsed.metadata.currency
            or (matched_account.currency if matched_account else user.default_currency),
            credit_limit=parsed.metadata.credit_limit,
            current_balance=parsed.metadata.closing_balance,
        )

        # Normalize, categorize, and cross-match every parsed row without mutating DB
        src_type = (
            TransactionSourceType.CARD_STATEMENT_LINE
            if detected_acc.account_type == AccountType.CREDIT_CARD
            else TransactionSourceType.BANK_STATEMENT_LINE
        )
        preview_lines: list[StatementPreviewLine] = []
        already_imported_count = 0
        matched_gmail_count = 0
        new_count = 0
        truncated_description_rows: list[int] = []
        unreliable_merchant_rows: set[int] = set()

        for line in parsed.lines:
            # PDF text extraction can merge a page region into one very long narration.
            # The shared normalization/classification APIs intentionally cap descriptions;
            # bound their inputs without discarding the full text shown in the review preview.
            normalization_description = line.description[:2000]
            if len(line.description) > 2000:
                truncated_description_rows.append(line.row_index)
            norm_res = normalize_transaction_data(
                TransactionNormalizeRequest(
                    description=normalization_description,
                    merchant_name=line.merchant_hint[:255] if line.merchant_hint else None,
                    amount=line.amount,
                    currency=detected_acc.currency,
                    occurred_at=_day_midday_utc(line.occurred_at),
                    direction=line.direction.value,
                    payment_method=line.payment_method_hint.value
                    if line.payment_method_hint
                    else None,
                    reference_number=(line.reference_number[:64] if line.reference_number else None),
                )
            )
            pm = (
                line.payment_method_hint
                or norm_res.payment_method
                or (
                    PaymentMethod.CREDIT_CARD
                    if detected_acc.account_type == AccountType.CREDIT_CARD
                    else PaymentMethod.BANK_TRANSFER
                )
            )
            merchant_candidate = (norm_res.cleaned_merchant_name or line.merchant_hint or "").strip()
            cleaned_merchant = merchant_candidate if len(merchant_candidate) <= 160 else None
            if merchant_candidate and cleaned_merchant is None:
                unreliable_merchant_rows.add(line.row_index)
            cleaned_desc = norm_res.normalized_description or line.description

            # Determine kind cleanly (self-transfer / card bill / refund / income / expense)
            kind = norm_res.kind or (
                TransactionKind.EXPENSE
                if line.direction == TransactionDirection.DEBIT
                else TransactionKind.INCOME
            )
            if _CARD_BILL_MERCHANT_RE.search(f"{cleaned_merchant or ''} {line.description}"):
                kind = (
                    TransactionKind.CARD_PAYMENT
                    if line.direction == TransactionDirection.DEBIT
                    else TransactionKind.REFUND
                )
            elif _is_self_transfer(
                description=line.description,
                merchant_hint=cleaned_merchant,
                holder_name=parsed.metadata.holder_name,
                user_name=user.full_name,
                other_account_last4s=other_last4s,
            ):
                kind = TransactionKind.TRANSFER
            elif (
                detected_acc.account_type == AccountType.CREDIT_CARD
                and line.direction == TransactionDirection.CREDIT
            ):
                if re.search(r"\b(?:payment|bbps|neft|imps|thank\s+you)\b", line.description, re.I):
                    kind = TransactionKind.CARD_PAYMENT
                else:
                    kind = TransactionKind.REFUND
            elif (
                detected_acc.account_type != AccountType.CREDIT_CARD
                and line.direction == TransactionDirection.CREDIT
            ):
                if _INVESTMENT_TRANSFER_RE.search(line.description):
                    kind = TransactionKind.TRANSFER

            # Categorize preview cleanly
            cat_res = await self.categorization_service.categorize_preview(
                user,
                TransactionCategorizeRequest(
                    merchant_name=cleaned_merchant,
                    description=normalization_description,
                    amount=line.amount,
                    direction=line.direction,
                    kind=kind,
                    payment_method=pm,
                    occurred_at=_day_midday_utc(line.occurred_at),
                    use_llm_fallback=False,
                ),
            )
            assigned_category = cat_res.category
            assigned_subcategory = cat_res.subcategory
            if _INVESTMENT_TRANSFER_RE.search(f"{cleaned_merchant or ''} {line.description}"):
                assigned_category = (
                    "Investments" if assigned_category == "Shopping" else assigned_category
                )

            # A fallback inferred from a description can accidentally include the
            # whole page (address, footer, or adjacent columns). Never present that
            # as a merchant or persist it as a canonical identity.
            resolved_preview_merchant = cat_res.canonical_merchant_name
            if resolved_preview_merchant and len(resolved_preview_merchant) > 160:
                resolved_preview_merchant = None
                unreliable_merchant_rows.add(line.row_index)

            # Deduplication & Email cross-match detection
            existing_src = await self.source_repo.get_by_user_source_ref(
                user.id,
                source_type=src_type,
                external_ref=line.external_ref,
            )
            reconcile_status = "new"
            matched_tx_id: uuid.UUID | None = None
            matched_tx_merchant: str | None = None
            matched_tx_desc: str | None = None
            include_row = True

            if existing_src is not None:
                reconcile_status = "already_imported"
                matched_tx_id = existing_src.transaction_id
                include_row = False
                already_imported_count += 1
            elif matched_account is not None:
                cand_tx = await self._find_best_email_match(
                    user_id=user.id,
                    account_id=matched_account.id,
                    line=line,
                    cleaned_merchant=cleaned_merchant,
                    currency=detected_acc.currency,
                )
                if cand_tx is not None:
                    reconcile_status = "matched_email"
                    matched_tx_id = cand_tx.id
                    matched_tx_merchant = cand_tx.merchant_name
                    matched_tx_desc = cand_tx.description
                    matched_gmail_count += 1
                else:
                    new_count += 1
            else:
                new_count += 1

            preview_lines.append(
                StatementPreviewLine(
                    row_index=line.row_index,
                    occurred_at=line.occurred_at,
                    description=line.description,
                    cleaned_description=cleaned_desc,
                    merchant_name=resolved_preview_merchant or cleaned_merchant,
                    amount=line.amount,
                    currency=detected_acc.currency,
                    direction=line.direction,
                    kind=kind,
                    payment_method=pm,
                    category=assigned_category,
                    subcategory=assigned_subcategory,
                    reference_number=line.reference_number,
                    balance=line.balance,
                    external_ref=line.external_ref,
                    reconcile_status=reconcile_status,
                    matched_transaction_id=matched_tx_id,
                    matched_transaction_merchant=matched_tx_merchant,
                    matched_transaction_description=matched_tx_desc,
                    include=include_row,
                )
            )

        warnings = list(parsed.warnings)
        if truncated_description_rows:
            row_list = ", ".join(str(row) for row in truncated_description_rows[:10])
            more_rows = len(truncated_description_rows) - 10
            suffix = f" (+{more_rows} more)" if more_rows > 0 else ""
            warnings.append(
                "Long extracted descriptions were shortened for transaction analysis on row(s) "
                f"{row_list}{suffix}; the full text remains visible in the import preview."
            )
        if unreliable_merchant_rows:
            row_list = ", ".join(str(row) for row in sorted(unreliable_merchant_rows)[:10])
            more_rows = len(unreliable_merchant_rows) - 10
            suffix = f" (+{more_rows} more)" if more_rows > 0 else ""
            warnings.append(
                "Some extracted merchant names included unrelated statement text, so they were "
                f"left blank on row(s) {row_list}{suffix}. Review those rows before importing."
            )
        val_status, comp_close, disc, run_mismatches = _validate_statement_math(
            meta=parsed.metadata,
            lines=parsed.lines,
            warnings=warnings,
        )
        validation = StatementValidationSummary(
            status=val_status,
            opening_balance=parsed.metadata.opening_balance,
            closing_balance=parsed.metadata.closing_balance,
            computed_closing_balance=comp_close,
            discrepancy=disc,
            total_debits=parsed.metadata.total_debits or Decimal("0.00"),
            total_credits=parsed.metadata.total_credits or Decimal("0.00"),
            line_count=len(preview_lines),
            running_balance_mismatches=run_mismatches,
            already_imported_lines=already_imported_count,
            matched_gmail_lines=matched_gmail_count,
            new_lines=new_count,
            warnings=warnings,
        )

        return StatementImportPreviewResponse(
            status="duplicate_file" if existing_stmt is not None else "ready",
            is_password_protected=parsed.is_password_protected,
            invalid_password=False,
            file_name=payload.file_name,
            file_format=parsed.file_format,
            file_hash=parsed.file_hash,
            parsed_by=parsed.parsed_by,
            page_count=parsed.page_count,
            duplicate_statement_id=existing_stmt.id if existing_stmt else None,
            statement_type=detected_acc.account_type == AccountType.CREDIT_CARD
            and StatementType.CREDIT_CARD
            or StatementType.BANK,
            statement_period_start=parsed.metadata.statement_period_start,
            statement_period_end=parsed.metadata.statement_period_end,
            due_date=parsed.metadata.due_date,
            minimum_due=parsed.metadata.minimum_due,
            detected_account=detected_acc,
            validation=validation,
            lines=preview_lines,
        )

    async def _find_best_email_match(
        self,
        *,
        user_id: uuid.UUID,
        account_id: uuid.UUID,
        line: ParsedStatementLine,
        cleaned_merchant: str | None,
        currency: str,
    ) -> Transaction | None:
        candidates = await self.tx_repo.find_duplicate_candidates(
            user_id,
            amount=line.amount,
            occurred_at=_day_midday_utc(line.occurred_at),
            window_hours=72,
            account_id=account_id,
        )
        best: Transaction | None = None
        best_score = 0.0
        for cand in candidates:
            if cand.direction != line.direction or cand.currency != currency:
                continue
            sources = await self.source_repo.list_by_transaction(cand.id, user_id)
            score = 0.4
            if line.reference_number and any(
                src.reference_number
                and src.reference_number.lower() == line.reference_number.lower()
                for src in sources
            ):
                score = 1.0
            else:
                sim = compute_merchant_similarity(cleaned_merchant, cand.merchant_name)
                if sim is not None and sim >= 0.7:
                    score += 0.45 * sim
                elif abs((cand.occurred_at.date() - line.occurred_at).days) <= 1:
                    score += 0.35
            if score > best_score and score >= 0.70:
                best_score = score
                best = cand
        return best

    async def commit_import(
        self,
        user: User,
        payload: StatementImportCommitRequest,
    ) -> StatementImportCommitResponse:
        """Create/update account, register Statement, and commit statement-first ledger lines."""
        file_bytes: bytes | None = None
        att_row: EmailAttachment | None = None
        if payload.content_base64:
            try:
                file_bytes = base64.b64decode(payload.content_base64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise DomainValidationError("content_base64 must be valid base64 data") from exc
            resolved_hash = hashlib.sha256(file_bytes).hexdigest()
        elif payload.email_attachment_id is not None:
            att_row = await self.statement_service.attachment_repo.get_by_id_for_user(
                payload.email_attachment_id,
                user.id,
                include_record=True,
            )
            if (
                att_row
                and att_row.raw_record
                and att_row.raw_record.connection_id
                and att_row.raw_record.gmail_message_id
                and att_row.gmail_attachment_id
            ):
                conn = await self.statement_service.integration_service.get_connection(
                    user, att_row.raw_record.connection_id
                )
                tok, _ = await self.statement_service.integration_service.get_valid_access_token(
                    conn
                )
                file_bytes = await self.statement_service.gmail_client.get_attachment(
                    tok, att_row.raw_record.gmail_message_id, att_row.gmail_attachment_id
                )
                resolved_hash = hashlib.sha256(file_bytes).hexdigest()
            elif payload.file_hash:
                resolved_hash = payload.file_hash.strip().lower()
            else:
                raise DomainValidationError("Could not resolve statement attachment bytes or hash.")
        elif payload.file_hash:
            resolved_hash = payload.file_hash.strip().lower()
        else:
            raise DomainValidationError(
                "Provide content_base64, email_attachment_id, or file_hash."
            )

        account, account_created, account_updated = await self._resolve_or_upsert_account(
            user, payload
        )

        stmt_type = (
            StatementType.CREDIT_CARD
            if account.account_type == AccountType.CREDIT_CARD
            else StatementType.BANK
        )
        reg_res = await self.statement_service.register_statement(
            user,
            StatementCreate(
                account_id=account.id,
                statement_type=stmt_type,
                file_name=payload.file_name,
                file_hash=resolved_hash,
                statement_period_start=payload.statement_period_start,
                statement_period_end=payload.statement_period_end,
                opening_balance=payload.opening_balance,
                closing_balance=payload.closing_balance,
                total_debits=payload.total_debits,
                total_credits=payload.total_credits,
                due_date=payload.due_date,
                minimum_due=payload.minimum_due,
                processing_status=StatementProcessingStatus.COMPLETED,
            ),
        )
        statement_id = reg_res.statement.id

        src_type = (
            TransactionSourceType.CARD_STATEMENT_LINE
            if stmt_type == StatementType.CREDIT_CARD
            else TransactionSourceType.BANK_STATEMENT_LINE
        )

        created_count = 0
        matched_count = 0
        skipped_count = 0
        removed_assistant_transactions = 0
        statement_represented_ids = {
            line.matched_transaction_id
            for line in payload.lines
            if line.matched_transaction_id is not None
        }
        anchor_before_commit = account.balance_as_of
        merchant_cache: dict[str, tuple[uuid.UUID | None, str | None]] = {}

        for line in payload.lines:
            if not line.include:
                continue
            ext_ref = line.external_ref.strip()
            existing_src = await self.source_repo.get_by_user_source_ref(
                user.id,
                source_type=src_type,
                external_ref=ext_ref,
            )
            if existing_src is not None:
                skipped_count += 1
                continue

            # Resolve canonical merchant cleanly with per-commit memoization
            canonical_merchant = (line.merchant_name or "").strip() or None
            resolved_merchant_id: uuid.UUID | None = None
            cache_key = ""
            merchant_hint = (line.merchant_name or "").strip()
            if len(merchant_hint) > 160:
                merchant_hint = ""
                canonical_merchant = None
            else:
                cache_key = merchant_hint.lower()
            if cache_key and cache_key in merchant_cache:
                resolved_merchant_id, cached_name = merchant_cache[cache_key]
                if cached_name:
                    canonical_merchant = cached_name
            # Only resolve explicit merchant candidates. A description-only
            # fallback can turn a merged PDF page block into a bogus merchant.
            elif merchant_hint:
                m_res = await self.merchant_service.resolve_merchant(
                    user,
                    MerchantResolveRequest(
                        raw_merchant_name=merchant_hint,
                        # Merchant resolution only needs a short text hint; real-world
                        # statement narrations can contain long reference blocks.
                        description=(line.description or "")[:2000] or None,
                        source_type=src_type.value,
                        auto_create=True,
                        increment_usage=True,
                    ),
                )
                resolved_merchant_id = m_res.merchant_id
                if m_res.canonical_name:
                    canonical_merchant = m_res.canonical_name
                if cache_key:
                    merchant_cache[cache_key] = (resolved_merchant_id, m_res.canonical_name)

            occurred_dt = _day_midday_utc(line.occurred_at)
            matched_tx: Transaction | None = None
            if line.matched_transaction_id is not None:
                matched_tx = await self.tx_repo.get_by_id_for_user(
                    line.matched_transaction_id,
                    user.id,
                    include_sources=True,
                )

            if matched_tx is not None:
                # Statement-first reconciliation: statement amount & date are authoritative,
                # while rich email merchant/order descriptions stay preserved!
                for src in matched_tx.sources:
                    src.is_primary = False
                matched_tx.amount = line.amount
                if matched_tx.occurred_at.date() != line.occurred_at:
                    matched_tx.occurred_at = occurred_dt
                matched_tx.status = TransactionStatus.RECONCILED
                if not matched_tx.merchant_id and resolved_merchant_id is not None:
                    matched_tx.merchant_id = resolved_merchant_id
                if canonical_merchant and (
                    not matched_tx.merchant_name
                    or _is_generic_statement_text(matched_tx.merchant_name)
                ):
                    matched_tx.merchant_name = canonical_merchant
                if not matched_tx.category and line.category:
                    matched_tx.category = line.category
                    matched_tx.subcategory = line.subcategory
                if (
                    matched_tx.description
                    and line.description
                    and line.description not in (matched_tx.notes or "")
                ):
                    stmt_note = f"Statement narration: {line.description}"
                    matched_tx.notes = (
                        f"{matched_tx.notes}\n{stmt_note}" if matched_tx.notes else stmt_note
                    )

                stmt_src = TransactionSource(
                    user_id=user.id,
                    transaction_id=matched_tx.id,
                    statement_id=statement_id,
                    source_type=src_type,
                    external_ref=ext_ref,
                    is_primary=True,
                    raw_text=line.description or None,
                    extracted_amount=line.amount,
                    extracted_currency=line.currency,
                    extracted_at=occurred_dt,
                    reference_number=line.reference_number,
                    confidence=Decimal("1.000"),
                )
                await self.source_repo.add(stmt_src)
                await self.match_repo.add(
                    TransactionMatch(
                        user_id=user.id,
                        transaction_id=matched_tx.id,
                        statement_id=statement_id,
                        transaction_source_id=stmt_src.id,
                        source_type=src_type,
                        external_ref=ext_ref,
                        status=MatchStatus.AUTO_CONFIRMED,
                        confidence=Decimal("0.980"),
                        match_rule="statement_first_reconcile",
                        reason=(
                            "Matched statement line to Gmail/ledger record "
                            "with statement-first priority"
                        ),
                        decided_at=datetime.now(UTC),
                    )
                )
                matched_count += 1
            else:
                new_tx = Transaction(
                    id=uuid.uuid4(),
                    user_id=user.id,
                    account_id=account.id,
                    merchant_id=resolved_merchant_id,
                    direction=line.direction,
                    kind=line.kind,
                    amount=line.amount,
                    currency=line.currency,
                    occurred_at=occurred_dt,
                    merchant_name=canonical_merchant,
                    description=line.cleaned_description or line.description,
                    category=line.category,
                    subcategory=line.subcategory,
                    payment_method=line.payment_method,
                    status=TransactionStatus.RECONCILED,
                    notes=f"Imported from statement {payload.file_name}",
                )
                await self.tx_repo.add(new_tx)
                await self.source_repo.add(
                    TransactionSource(
                        user_id=user.id,
                        transaction_id=new_tx.id,
                        statement_id=statement_id,
                        source_type=src_type,
                        external_ref=ext_ref,
                        is_primary=True,
                        raw_text=line.description or None,
                        extracted_amount=line.amount,
                        extracted_currency=line.currency,
                        extracted_at=occurred_dt,
                        reference_number=line.reference_number,
                        confidence=Decimal("1.000"),
                    )
                )
                # If no authoritative closing_balance override, update balance for post-anchor lines
                if payload.closing_balance is None and (
                    anchor_before_commit is None or occurred_dt > anchor_before_commit
                ):
                    _apply_account_balance_delta(
                        account, direction=line.direction, amount=line.amount
                    )
                created_count += 1

        # A complete statement period is authoritative for assistant-recorded estimates.
        # Remove only assistant entries for this account and period that no statement row
        # matched. Transactions with another statement source are protected by the repo query.
        if payload.statement_period_start is not None and payload.statement_period_end is not None:
            stale_assistant = await self.tx_repo.list_unmatched_assistant_transactions_for_statement(
                user.id,
                account.id,
                start_at=datetime.combine(payload.statement_period_start, time.min, tzinfo=UTC),
                end_at=datetime.combine(payload.statement_period_end, time.max, tzinfo=UTC),
                represented_ids=statement_represented_ids,
            )
            for stale_tx in stale_assistant:
                _apply_account_balance_delta(
                    account,
                    direction=stale_tx.direction,
                    amount=stale_tx.amount,
                    invert=True,
                )
                await self.tx_repo.delete_by_id_direct(stale_tx.id, user.id)
                removed_assistant_transactions += 1

        # Apply authoritative account balance from statement closing_balance when newer
        if payload.update_account_balance and payload.closing_balance is not None:
            stmt_end = payload.statement_period_end or datetime.now(UTC).date()
            stmt_end_dt = _day_end_utc(stmt_end)
            if account.balance_as_of is None or stmt_end_dt >= account.balance_as_of:
                # For credit cards, closing_balance >= 0 represents amount owed; preserve sign.
                account.current_balance = payload.closing_balance
                account.balance_as_of = stmt_end_dt
                account_updated = True

        await self.session.flush()

        # Index uploaded statement content in RAG so AI Assistant answers from exact statement facts
        rag_doc_id: uuid.UUID | None = None
        embedded_chunks = 0
        if payload.index_rag and file_bytes is not None:
            rag_doc_id, embedded_chunks = await self._index_statement_rag(
                user=user,
                account=account,
                statement_id=statement_id,
                stmt_type=stmt_type,
                file_name=payload.file_name,
                file_bytes=file_bytes,
                file_hash=resolved_hash,
                password=payload.password,
                period_end=payload.statement_period_end,
            )

        if att_row is not None:
            att_row.content_hash = resolved_hash
            att_row.error_message = None
            att_row.processing_status = AttachmentProcessingStatus.PROCESSED

        await self.session.commit()
        refreshed_stmt = await self.statement_repo.get_by_id_for_user(
            statement_id, user.id, include_account=True
        )
        serialized_stmt = (
            _serialize_statement(refreshed_stmt)
            if refreshed_stmt is not None
            else reg_res.statement
        )
        return StatementImportCommitResponse(
            statement=serialized_stmt,
            account_id=account.id,
            account_created=account_created,
            account_updated=account_updated,
            created_transactions=created_count,
            matched_email_transactions=matched_count,
            skipped_already_imported=skipped_count,
            removed_assistant_transactions=removed_assistant_transactions,
            rag_document_id=rag_doc_id,
            embedded_chunks=embedded_chunks,
        )

    async def _resolve_or_upsert_account(
        self,
        user: User,
        payload: StatementImportCommitRequest,
    ) -> tuple[FinancialAccount, bool, bool]:
        if payload.account_id is not None and not payload.create_account:
            account = await self.account_repo.get_by_id_for_user(
                payload.account_id,
                user.id,
                include_card=True,
            )
            if account is None:
                raise NotFoundError("Financial account not found")
            updated = False
            if payload.institution and not account.institution:
                account.institution = payload.institution.strip()[:120]
                updated = True
            if payload.masked_number and not account.masked_number:
                account.masked_number = payload.masked_number.strip()[:16]
                updated = True
            if (
                account.credit_card is not None
                and payload.credit_limit is not None
                and payload.credit_limit > 0
            ):
                account.credit_card.credit_limit = payload.credit_limit
                updated = True
            return account, False, updated

        # Create new account (and CreditCard row if credit_card)
        acc_name = (payload.account_name or "").strip()
        if not acc_name:
            inst = payload.institution or "Imported"
            acc_name = (
                f"{inst} Card •••• {payload.last_four_digits}"
                if payload.account_type == AccountType.CREDIT_CARD and payload.last_four_digits
                else (
                    f"{inst} XX{payload.last_four_digits}"
                    if payload.last_four_digits
                    else f"{inst} Account"
                )
            )

        masked = payload.masked_number or (
            f"XX{payload.last_four_digits}" if payload.last_four_digits else None
        )
        account = FinancialAccount(
            user_id=user.id,
            name=acc_name[:120],
            account_type=payload.account_type,
            institution=payload.institution.strip()[:120] if payload.institution else None,
            masked_number=masked[:16] if masked else None,
            currency=payload.currency.upper(),
            current_balance=payload.closing_balance or Decimal("0.00"),
            balance_as_of=(
                _day_end_utc(payload.statement_period_end)
                if payload.statement_period_end
                else datetime.now(UTC)
            ),
            is_active=True,
        )
        await self.account_repo.add(account)

        if payload.account_type == AccountType.CREDIT_CARD:
            last4 = payload.last_four_digits or "0000"
            stmt_day = payload.statement_period_end.day if payload.statement_period_end else 15
            due_day = payload.due_date.day if payload.due_date else 5
            card = CreditCard(
                user_id=user.id,
                account_id=account.id,
                card_network=CardNetwork.OTHER,
                last_four_digits=last4,
                credit_limit=payload.credit_limit or Decimal("100000.00"),
                statement_day=max(1, min(31, stmt_day)),
                payment_due_day=max(1, min(31, due_day)),
                grace_period_days=15,
                is_active=True,
            )
            card.account = account
            await self.card_repo.add(card)

        return account, True, False

    async def _index_statement_rag(
        self,
        *,
        user: User,
        account: FinancialAccount,
        statement_id: uuid.UUID,
        stmt_type: StatementType,
        file_name: str,
        file_bytes: bytes,
        file_hash: str,
        password: str | None,
        period_end: date | None,
    ) -> tuple[uuid.UUID | None, int]:
        from app.modules.rag.document_service import (
            DocumentIntelligenceService,
            extract_pdf_text_in_memory,
        )
        from app.modules.rag.embedding_service import DocumentEmbeddingService
        from app.modules.rag.schemas import TextDocumentIngestRequest

        try:
            if file_name.lower().endswith(".pdf") or file_bytes.lstrip()[:5] == b"%PDF-":
                raw_text, page_count = extract_pdf_text_in_memory(file_bytes, password=password)
                origin = DocumentSourceOrigin.STATEMENT_PDF
            else:
                raw_text = file_bytes.decode("utf-8-sig", errors="replace")
                page_count = None
                origin = DocumentSourceOrigin.MANUAL_TEXT
        except Exception:
            return None, 0

        doc_type = (
            FinancialDocumentType.CREDIT_CARD_STATEMENT
            if stmt_type == StatementType.CREDIT_CARD
            else FinancialDocumentType.BANK_STATEMENT
        )
        emb_svc = DocumentEmbeddingService(self.session)
        doc_svc = DocumentIntelligenceService(self.session, embedding_service=emb_svc)
        res = await doc_svc.ingest_text_document(
            user,
            TextDocumentIngestRequest(
                title=f"{account.name} — {file_name}"[:255],
                raw_text=raw_text,
                source_ref=f"stmt:{statement_id}",
                document_type=doc_type,
                source_origin=origin,
                document_date=_day_midday_utc(period_end) if period_end else datetime.now(UTC),
                account_id=account.id,
                statement_id=statement_id,
                metadata={"file_name": file_name, "file_sha256": file_hash},
                auto_index=True,
            ),
            page_count=page_count,
            classification_hint="statement",
        )
        return (res.document.id if res.document else None), res.embedded_chunks

    async def preview_from_email_attachment(
        self,
        user: User,
        attachment_id: uuid.UUID,
        *,
        account_id: uuid.UUID | None = None,
        password: str | None = None,
        use_llm: bool = True,
    ) -> StatementImportPreviewResponse:
        """Download a Gmail PDF/CSV statement attachment and preview full import."""
        att = await self.statement_service.attachment_repo.get_by_id_for_user(
            attachment_id,
            user.id,
            include_record=True,
        )
        if att is None:
            raise NotFoundError("Email attachment not found")

        record = att.raw_record
        if (
            record is None
            or not record.connection_id
            or not record.gmail_message_id
            or not att.gmail_attachment_id
        ):
            raise DomainValidationError(
                "Attachment is missing its Gmail message reference and cannot be downloaded."
            )

        connection = await self.statement_service.integration_service.get_connection(
            user, record.connection_id
        )
        access_token, _ = await self.statement_service.integration_service.get_valid_access_token(
            connection
        )
        raw_bytes = await self.statement_service.gmail_client.get_attachment(
            access_token,
            record.gmail_message_id,
            att.gmail_attachment_id,
        )
        preview = await self.preview_import(
            user,
            StatementImportPreviewRequest(
                file_name=att.filename,
                content_base64=base64.b64encode(raw_bytes).decode("ascii"),
                account_id=account_id,
                password=password,
                use_llm=use_llm,
            ),
        )
        preview.email_attachment_id = att.id
        return preview

    async def queue_preview_job(
        self,
        user: User,
        payload: StatementImportPreviewRequest,
    ) -> StatementImportJobQueuedResponse:
        """Queue statement parsing & validation on the durable PostgreSQL worker."""
        try:
            file_bytes = base64.b64decode(payload.content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise DomainValidationError("content_base64 must be valid base64 data") from exc
        if not file_bytes:
            raise DomainValidationError("Uploaded statement file cannot be empty.")

        job_envelope = json.dumps(
            {
                "action": "preview",
                "payload": payload.model_dump(mode="json"),
            }
        )
        job = await self.job_repo.create_job(
            user_id=user.id,
            connection_id=None,
            email_sync_id=None,
            job_type=IngestionJobType.STATEMENT_UPLOAD,
            search_query=job_envelope,
        )
        await self.session.commit()
        return StatementImportJobQueuedResponse(
            job_id=job.id,
            status=job.status,
            action="preview",
            created_at=job.created_at,
        )

    async def queue_attachment_preview_job(
        self,
        user: User,
        attachment_id: uuid.UUID,
        payload: StatementPreviewAttachmentRequest,
    ) -> StatementImportJobQueuedResponse:
        """Queue synced Gmail PDF/CSV statement preview on the durable PostgreSQL worker."""
        att = await self.statement_service.attachment_repo.get_by_id_for_user(
            attachment_id, user.id, include_record=False
        )
        if att is None:
            raise NotFoundError("Email attachment not found")

        job_envelope = json.dumps(
            {
                "action": "preview_attachment",
                "attachment_id": str(attachment_id),
                "payload": payload.model_dump(mode="json"),
            }
        )
        job = await self.job_repo.create_job(
            user_id=user.id,
            connection_id=None,
            email_sync_id=None,
            job_type=IngestionJobType.STATEMENT_UPLOAD,
            search_query=job_envelope,
        )
        await self.session.commit()
        return StatementImportJobQueuedResponse(
            job_id=job.id,
            status=job.status,
            action="preview",
            created_at=job.created_at,
        )

    async def queue_commit_job(
        self,
        user: User,
        payload: StatementImportCommitRequest,
    ) -> StatementImportJobQueuedResponse:
        """Queue statement ledger import & RAG indexing on the durable PostgreSQL worker."""
        job_envelope = json.dumps(
            {
                "action": "commit",
                "payload": payload.model_dump(mode="json"),
            }
        )
        job = await self.job_repo.create_job(
            user_id=user.id,
            connection_id=None,
            email_sync_id=None,
            job_type=IngestionJobType.STATEMENT_UPLOAD,
            search_query=job_envelope,
            page_token_checkpoint=None,
        )
        job.messages_discovered = len([ln for ln in payload.lines if ln.include])
        await self.session.commit()
        return StatementImportJobQueuedResponse(
            job_id=job.id,
            status=job.status,
            action="commit",
            created_at=job.created_at,
        )

    async def get_import_job_status(
        self,
        user: User,
        job_id: uuid.UUID,
    ) -> StatementImportJobStatusResponse:
        """Return live worker job status and deserialized preview/commit result."""
        job = await self.job_repo.get_by_id_for_user(job_id, user.id)
        if job is None or job.job_type != IngestionJobType.STATEMENT_UPLOAD:
            raise NotFoundError("Statement import job not found")

        action: str | None = None
        preview_res: StatementImportPreviewResponse | None = None
        commit_res: StatementImportCommitResponse | None = None

        details = job.error_details if isinstance(job.error_details, dict) else None
        if details is not None:
            raw_action = details.get("action")
            if isinstance(raw_action, str):
                action = raw_action
            raw_res = details.get("result")
            if isinstance(raw_res, dict) and job.status in {
                IngestionJobStatus.COMPLETED,
                IngestionJobStatus.PARTIAL_SUCCESS,
            }:
                if action in {"preview", "preview_attachment"}:
                    preview_res = StatementImportPreviewResponse.model_validate(raw_res)
                elif action == "commit":
                    commit_res = StatementImportCommitResponse.model_validate(raw_res)

        if (
            action is None
            and isinstance(job.search_query, str)
            and job.search_query.startswith("{")
        ):
            try:
                queued = json.loads(job.search_query)
                if isinstance(queued, dict) and isinstance(queued.get("action"), str):
                    action = queued["action"]
            except ValueError:
                pass

        return StatementImportJobStatusResponse(
            job_id=job.id,
            status=job.status,
            action=action,
            messages_discovered=job.messages_discovered,
            messages_processed=job.messages_processed,
            messages_skipped=job.messages_skipped,
            error_code=job.error_code,
            error_message=job.error_message,
            started_at=job.started_at,
            completed_at=job.completed_at,
            preview_result=preview_res,
            commit_result=commit_res,
        )

    async def execute_queued_statement_job(
        self,
        user: User,
        job: IngestionJob,
    ) -> None:
        """Run a claimed STATEMENT_UPLOAD job inside the PostgreSQL worker."""
        if not job.search_query:
            job.retry_count = job.max_retries
            await self.job_repo.mark_failed(
                job,
                error_code="missing_payload",
                error_message="Statement worker job has no queued payload.",
            )
            await self.session.commit()
            return

        try:
            envelope = json.loads(job.search_query)
        except ValueError as exc:
            job.retry_count = job.max_retries
            job.search_query = None
            await self.job_repo.mark_failed(
                job,
                error_code="invalid_payload",
                error_message=f"Invalid statement job payload: {exc}",
            )
            await self.session.commit()
            return

        action = str(envelope.get("action") or "")
        raw_payload = envelope.get("payload") or {}
        try:
            if action == "preview":
                req_prev = StatementImportPreviewRequest.model_validate(raw_payload)
                res_prev = await self.preview_import(user, req_prev)
                job.messages_discovered = len(res_prev.lines)
                job.messages_processed = len(res_prev.lines)
                result_payload = res_prev.model_dump(mode="json")
            elif action == "preview_attachment":
                att_id = uuid.UUID(str(envelope["attachment_id"]))
                req_att = StatementPreviewAttachmentRequest.model_validate(raw_payload)
                res_att = await self.preview_from_email_attachment(
                    user,
                    att_id,
                    account_id=req_att.account_id,
                    password=req_att.password,
                    use_llm=req_att.use_llm,
                )
                job.messages_discovered = len(res_att.lines)
                job.messages_processed = len(res_att.lines)
                result_payload = res_att.model_dump(mode="json")
            elif action == "commit":
                req_commit = StatementImportCommitRequest.model_validate(raw_payload)
                res_commit = await self.commit_import(user, req_commit)
                job.messages_discovered = len([ln for ln in req_commit.lines if ln.include])
                job.messages_processed = (
                    res_commit.created_transactions + res_commit.matched_email_transactions
                )
                job.messages_skipped = res_commit.skipped_already_imported
                result_payload = res_commit.model_dump(mode="json")
            else:
                raise DomainValidationError(f"Unsupported statement worker action: {action}")
        except (DomainValidationError, NotFoundError) as exc:
            job.retry_count = job.max_retries
            job.search_query = None
            await self.job_repo.mark_failed(
                job,
                error_code=exc.error_code,
                error_message=str(exc),
            )
            await self.session.commit()
            return

        # Clear raw uploaded base64 / password payload after completion and persist output
        job.search_query = None
        job.error_details = {"action": action, "result": result_payload}
        await self.job_repo.mark_completed(job)
        await self.session.commit()
