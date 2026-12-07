"""Application service for TransactionMatch evaluation and reconciliation workflows."""

import re
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from difflib import SequenceMatcher

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, DomainValidationError, NotFoundError
from app.models.transaction import Transaction, TransactionStatus
from app.models.transaction_match import MatchStatus, TransactionMatch
from app.models.transaction_source import TransactionSource
from app.models.user import User
from app.repositories.raw_financial_record_repository import RawFinancialRecordRepository
from app.repositories.statement_repository import StatementRepository
from app.repositories.transaction_match_repository import TransactionMatchRepository
from app.repositories.transaction_repository import (
    TransactionRepository,
    TransactionSourceRepository,
)
from app.schemas.transaction_match import (
    CandidateMatchEvaluateRequest,
    CandidateMatchEvaluateResponse,
    TransactionMatchCreate,
    TransactionMatchListResponse,
    TransactionMatchResponse,
)

_TOKEN_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_MERCHANT_STOPWORDS: frozenset[str] = frozenset({"pvt", "ltd", "private", "limited", "inc", "llp"})


def _merchant_tokens(name: str) -> set[str]:
    """Extract normalized alphanumeric merchant tokens dropping legal suffixes."""
    parts = [
        tok
        for tok in _TOKEN_CLEAN_RE.split(name.lower())
        if tok and tok not in _MERCHANT_STOPWORDS
    ]
    return set(parts)


def compute_merchant_similarity(left: str | None, right: str | None) -> float | None:
    """Return similarity in ``[0.0, 1.0]`` when both merchant names are present, else ``None``."""
    if left is None or right is None:
        return None
    norm_left = " ".join(sorted(_merchant_tokens(left)))
    norm_right = " ".join(sorted(_merchant_tokens(right)))
    if not norm_left or not norm_right:
        return None
    if norm_left == norm_right:
        return 1.0

    tokens_left = _merchant_tokens(left)
    tokens_right = _merchant_tokens(right)
    if tokens_left & tokens_right:
        return len(tokens_left & tokens_right) / min(len(tokens_left), len(tokens_right))

    raw_left = _TOKEN_CLEAN_RE.sub("", left.lower())
    raw_right = _TOKEN_CLEAN_RE.sub("", right.lower())
    if (
        len(raw_left) >= 3
        and len(raw_right) >= 3
        and (raw_left in raw_right or raw_right in raw_left)
    ):
        return 0.9
    ratio = SequenceMatcher(None, raw_left, raw_right).ratio()
    return ratio if ratio >= 0.75 else 0.0


def _serialize_match(match: TransactionMatch) -> TransactionMatchResponse:
    """Serialize a ``TransactionMatch`` ORM entity."""
    return TransactionMatchResponse(
        id=match.id,
        transaction_id=match.transaction_id,
        matched_transaction_id=match.matched_transaction_id,
        raw_financial_record_id=match.raw_financial_record_id,
        statement_id=match.statement_id,
        transaction_source_id=match.transaction_source_id,
        source_type=match.source_type,
        external_ref=match.external_ref,
        status=match.status,
        confidence=match.confidence,
        match_rule=match.match_rule,
        evidence=match.evidence,
        reason=match.reason,
        decided_at=match.decided_at,
        created_at=match.created_at,
        updated_at=match.updated_at,
    )


class TransactionMatchService:
    """Reconciles financial evidence onto canonical transactions without blind merging."""

    def __init__(self, session: AsyncSession) -> None:
        """Initialize the transaction match service with session-bound repositories."""
        self.session = session
        self.match_repo = TransactionMatchRepository(session)
        self.tx_repo = TransactionRepository(session)
        self.source_repo = TransactionSourceRepository(session)
        self.raw_record_repo = RawFinancialRecordRepository(session)
        self.statement_repo = StatementRepository(session)

    async def _validate_optional_links(
        self,
        user_id: uuid.UUID,
        *,
        raw_financial_record_id: uuid.UUID | None,
        statement_id: uuid.UUID | None,
    ) -> None:
        """Ensure optional raw record and statement foreign keys belong to ``user_id``."""
        if raw_financial_record_id is not None:
            raw_rec = await self.raw_record_repo.get_by_id_for_user(
                raw_financial_record_id,
                user_id,
                include_attachments=False,
            )
            if raw_rec is None:
                raise NotFoundError("Raw financial record not found")
        if statement_id is not None:
            stmt_doc = await self.statement_repo.get_by_id_for_user(
                statement_id,
                user_id,
                include_account=False,
            )
            if stmt_doc is None:
                raise NotFoundError("Statement not found")

    async def evaluate_candidate(
        self,
        user: User,
        payload: CandidateMatchEvaluateRequest,
    ) -> CandidateMatchEvaluateResponse:
        """Match incoming evidence against existing canonical transactions.

        Never auto-confirms solely on matching amount; requires either an identical
        ``reference_number`` or compatible merchant + time window, and blocks merges
        when two non-empty merchant names clearly conflict.
        """
        external_ref = payload.external_ref.strip()
        existing_source = await self.source_repo.get_by_user_source_ref(
            user.id,
            source_type=payload.source_type,
            external_ref=external_ref,
        )
        if existing_source is not None:
            existing_match = await self.match_repo.find_existing_for_source_ref(
                user.id,
                transaction_id=existing_source.transaction_id,
                source_type=payload.source_type,
                external_ref=external_ref,
            )
            return CandidateMatchEvaluateResponse(
                outcome="auto_confirmed",
                match=_serialize_match(existing_match) if existing_match is not None else None,
                attached_source_id=existing_source.id,
                canonical_transaction_id=existing_source.transaction_id,
            )

        await self._validate_optional_links(
            user.id,
            raw_financial_record_id=payload.raw_financial_record_id,
            statement_id=payload.statement_id,
        )

        candidates = await self.tx_repo.find_duplicate_candidates(
            user.id,
            amount=payload.amount,
            occurred_at=payload.occurred_at,
            window_hours=payload.window_hours,
            account_id=payload.account_id,
        )

        best_score = Decimal("0.000")
        best_tx: Transaction | None = None
        best_rule = ""
        best_reason = ""
        best_evidence: dict[str, object] = {}
        best_auto = False

        for candidate in candidates:
            if candidate.currency != payload.currency:
                continue

            sources = await self.source_repo.list_by_transaction(candidate.id, user.id)
            ref_match = bool(
                payload.reference_number
                and any(
                    src.reference_number
                    and src.reference_number.strip().lower()
                    == payload.reference_number.strip().lower()
                    for src in sources
                )
            )
            merchant_sim = compute_merchant_similarity(
                payload.merchant_name,
                candidate.merchant_name,
            )

            # Never merge or match when merchants clearly differ unless reference number matches.
            if not ref_match and merchant_sim is not None and merchant_sim < 0.3:
                continue

            time_diff_hours = round(
                abs((candidate.occurred_at - payload.occurred_at).total_seconds()) / 3600.0,
                2,
            )
            evidence_payload: dict[str, object] = {
                "amount": str(payload.amount),
                "currency": payload.currency,
                "time_diff_hours": time_diff_hours,
                "reference_match": ref_match,
                "merchant_similarity": round(merchant_sim, 3) if merchant_sim is not None else None,
                "candidate_merchant": candidate.merchant_name,
                "incoming_merchant": payload.merchant_name,
            }

            if ref_match:
                score = Decimal("0.990")
                rule = "reference_number_exact"
                reason = "Exact reference number and amount match within window"
                eligible_auto = True
            elif merchant_sim is not None and merchant_sim >= 0.7:
                score = Decimal("0.940") if time_diff_hours <= 24 else Decimal("0.880")
                rule = "exact_amount_merchant_window"
                reason = "Exact amount and compatible merchant within matching window"
                eligible_auto = score >= Decimal("0.900")
            else:
                score = Decimal("0.650")
                rule = "amount_window_only"
                reason = "Exact amount within window, requires confirmation (merchant unverified)"
                eligible_auto = False

            if score > best_score:
                best_score = score
                best_tx = candidate
                best_rule = rule
                best_reason = reason
                best_evidence = evidence_payload
                best_auto = eligible_auto

        if best_tx is None:
            return CandidateMatchEvaluateResponse(
                outcome="no_match",
                match=None,
                attached_source_id=None,
                canonical_transaction_id=None,
            )

        now = datetime.now(UTC)
        attached_source_id: uuid.UUID | None = None
        if best_auto and payload.auto_attach_on_high_confidence:
            source = TransactionSource(
                user_id=user.id,
                transaction_id=best_tx.id,
                raw_financial_record_id=payload.raw_financial_record_id,
                statement_id=payload.statement_id,
                source_type=payload.source_type,
                external_ref=external_ref,
                is_primary=False,
                raw_text=payload.raw_text,
                extracted_amount=payload.amount,
                extracted_currency=payload.currency,
                extracted_at=payload.occurred_at,
                extracted_payment_method=payload.payment_method,
                reference_number=payload.reference_number,
                confidence=best_score,
            )
            await self.source_repo.add(source)
            attached_source_id = source.id
            if best_tx.status == TransactionStatus.PENDING:
                best_tx.status = TransactionStatus.POSTED
            status_val = MatchStatus.AUTO_CONFIRMED
            decided_at: datetime | None = now
            outcome = "auto_confirmed"
        else:
            status_val = MatchStatus.SUGGESTED
            decided_at = None
            outcome = "suggested"

        match = TransactionMatch(
            user_id=user.id,
            transaction_id=best_tx.id,
            raw_financial_record_id=payload.raw_financial_record_id,
            statement_id=payload.statement_id,
            transaction_source_id=attached_source_id,
            source_type=payload.source_type,
            external_ref=external_ref,
            status=status_val,
            confidence=best_score,
            match_rule=best_rule,
            evidence=best_evidence,
            reason=best_reason,
            decided_at=decided_at,
        )
        await self.match_repo.add(match)
        return CandidateMatchEvaluateResponse(
            outcome=outcome,
            match=_serialize_match(match),
            attached_source_id=attached_source_id,
            canonical_transaction_id=best_tx.id,
        )

    async def create_match(
        self,
        user: User,
        payload: TransactionMatchCreate,
    ) -> TransactionMatchResponse:
        """Create a suggested TransactionMatch record for human/agent review."""
        tx = await self.tx_repo.get_by_id_for_user(
            payload.transaction_id,
            user.id,
            include_sources=False,
            include_account=False,
        )
        if tx is None:
            raise NotFoundError("Canonical transaction not found")

        if payload.matched_transaction_id is not None:
            matched_tx = await self.tx_repo.get_by_id_for_user(
                payload.matched_transaction_id,
                user.id,
                include_sources=False,
                include_account=False,
            )
            if matched_tx is None:
                raise NotFoundError("Matched transaction not found")

        await self._validate_optional_links(
            user.id,
            raw_financial_record_id=payload.raw_financial_record_id,
            statement_id=payload.statement_id,
        )

        match = TransactionMatch(
            user_id=user.id,
            transaction_id=payload.transaction_id,
            matched_transaction_id=payload.matched_transaction_id,
            raw_financial_record_id=payload.raw_financial_record_id,
            statement_id=payload.statement_id,
            source_type=payload.source_type,
            external_ref=payload.external_ref.strip() if payload.external_ref else None,
            status=MatchStatus.SUGGESTED,
            confidence=payload.confidence,
            match_rule=payload.match_rule.strip(),
            evidence=payload.evidence,
            reason=payload.reason,
        )
        await self.match_repo.add(match)
        return _serialize_match(match)

    async def confirm_match(
        self,
        user: User,
        match_id: uuid.UUID,
        *,
        reason: str | None = None,
    ) -> TransactionMatchResponse:
        """Confirm a suggested match, attaching or consolidating sources onto one transaction."""
        match = await self.match_repo.get_by_id_for_user(
            match_id,
            user.id,
            include_transactions=True,
        )
        if match is None:
            raise NotFoundError("Transaction match not found")
        if match.status == MatchStatus.REJECTED:
            raise ConflictError("Rejected matches cannot be confirmed")
        if match.status in (MatchStatus.CONFIRMED, MatchStatus.AUTO_CONFIRMED):
            return _serialize_match(match)

        tx = await self.tx_repo.get_by_id_for_user(
            match.transaction_id,
            user.id,
            include_sources=False,
            include_account=False,
        )
        if tx is None:
            raise NotFoundError("Canonical transaction not found")

        if (
            match.transaction_source_id is None
            and match.source_type is not None
            and match.external_ref is not None
        ):
            existing_src = await self.source_repo.get_by_user_source_ref(
                user.id,
                source_type=match.source_type,
                external_ref=match.external_ref,
            )
            if existing_src is not None:
                if existing_src.transaction_id != match.transaction_id:
                    raise ConflictError(
                        "Source reference is already attached to another transaction"
                    )
                match.transaction_source_id = existing_src.id
            else:
                new_src = TransactionSource(
                    user_id=user.id,
                    transaction_id=tx.id,
                    raw_financial_record_id=match.raw_financial_record_id,
                    statement_id=match.statement_id,
                    source_type=match.source_type,
                    external_ref=match.external_ref,
                    is_primary=False,
                    confidence=match.confidence,
                )
                await self.source_repo.add(new_src)
                match.transaction_source_id = new_src.id

        if match.matched_transaction_id is not None:
            duplicate_sources = await self.source_repo.list_by_transaction(
                match.matched_transaction_id,
                user.id,
            )
            for src in duplicate_sources:
                src.transaction_id = tx.id
                src.is_primary = False
            await self.source_repo.flush()

            dup_tx = await self.tx_repo.get_by_id_for_user(
                match.matched_transaction_id,
                user.id,
                include_sources=False,
                include_account=False,
            )
            if dup_tx is not None:
                await self.tx_repo.delete(dup_tx)
                match.matched_transaction_id = None

        if tx.status == TransactionStatus.PENDING:
            tx.status = TransactionStatus.RECONCILED

        match.status = MatchStatus.CONFIRMED
        match.decided_at = datetime.now(UTC)
        if reason:
            match.reason = reason

        await self.match_repo.flush()
        await self.match_repo.refresh(match, attribute_names=["updated_at"])
        return _serialize_match(match)

    async def reject_match(
        self,
        user: User,
        match_id: uuid.UUID,
        *,
        reason: str | None = None,
    ) -> TransactionMatchResponse:
        """Reject a suggested transaction match and preserve separate transactions."""
        match = await self.match_repo.get_by_id_for_user(
            match_id,
            user.id,
            include_transactions=False,
        )
        if match is None:
            raise NotFoundError("Transaction match not found")
        if match.status in (MatchStatus.CONFIRMED, MatchStatus.AUTO_CONFIRMED):
            raise DomainValidationError("Already confirmed matches cannot be rejected directly")

        match.status = MatchStatus.REJECTED
        match.decided_at = datetime.now(UTC)
        if reason:
            match.reason = reason
        await self.match_repo.flush()
        await self.match_repo.refresh(match, attribute_names=["updated_at"])
        return _serialize_match(match)

    async def list_matches(
        self,
        user: User,
        *,
        status: MatchStatus | None = None,
        transaction_id: uuid.UUID | None = None,
        statement_id: uuid.UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> TransactionMatchListResponse:
        """List TransactionMatch records owned by ``user``."""
        rows, total = await self.match_repo.list_by_user(
            user.id,
            status=status,
            transaction_id=transaction_id,
            statement_id=statement_id,
            limit=limit,
            offset=offset,
        )
        return TransactionMatchListResponse(
            items=[_serialize_match(row) for row in rows],
            total=total,
            limit=limit,
            offset=offset,
        )

    async def get_match(
        self,
        user: User,
        match_id: uuid.UUID,
    ) -> TransactionMatchResponse:
        """Fetch a single TransactionMatch record owned by ``user``."""
        match = await self.match_repo.get_by_id_for_user(
            match_id,
            user.id,
            include_transactions=False,
        )
        if match is None:
            raise NotFoundError("Transaction match not found")
        return _serialize_match(match)
