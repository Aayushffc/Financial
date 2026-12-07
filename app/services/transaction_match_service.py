"""Application service for TransactionMatch evaluation and advanced reconciliation."""

import re
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from difflib import SequenceMatcher
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, DomainValidationError, NotFoundError
from app.models.statement import StatementType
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
    DuplicateScanRequest,
    DuplicateScanResponse,
    MatchReviewQueueResponse,
    MatchTransactionSnapshot,
    PendingToSettledScanRequest,
    PendingToSettledScanResponse,
    RefundMatchRequest,
    RefundMatchScanResponse,
    ReviewQueueItem,
    StatementLineOutcome,
    StatementReconcileLinesRequest,
    StatementReconcileLinesResponse,
    TransactionMatchCreate,
    TransactionMatchListResponse,
    TransactionMatchResponse,
)
from app.services.statement_service import StatementService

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


def _snapshot_tx(tx: Transaction | None) -> MatchTransactionSnapshot | None:
    """Create a review-queue transaction snapshot without touching unloaded relations."""
    if tx is None:
        return None
    return MatchTransactionSnapshot(
        id=tx.id,
        account_id=tx.account_id,
        direction=tx.direction,
        kind=tx.kind,
        amount=tx.amount,
        currency=tx.currency,
        occurred_at=tx.occurred_at,
        merchant_name=tx.merchant_name,
        description=tx.description,
        payment_method=tx.payment_method,
        status=tx.status,
    )


class TransactionMatchService:
    """Reconciles refunds, duplicates, pending settlements, statements, and human review."""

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

    async def _consolidate_duplicate_transactions(
        self,
        *,
        user_id: uuid.UUID,
        keeper_tx: Transaction,
        duplicate_tx_id: uuid.UUID,
    ) -> None:
        """Move all provenance sources from ``duplicate_tx_id`` onto ``keeper_tx`` and delete."""
        await self.source_repo.reparent_sources(
            user_id,
            from_transaction_id=duplicate_tx_id,
            to_transaction_id=keeper_tx.id,
        )
        await self.tx_repo.delete_by_id_direct(duplicate_tx_id, user_id)

        keeper_tx.status = TransactionStatus.RECONCILED
        await self.tx_repo.flush()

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
        best_evidence: dict[str, Any] = {}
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
            evidence_payload: dict[str, Any] = {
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
                best_tx.status = TransactionStatus.RECONCILED
            elif payload.statement_id is not None:
                best_tx.status = TransactionStatus.RECONCILED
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

    async def match_refunds(
        self,
        user: User,
        payload: RefundMatchRequest,
    ) -> RefundMatchScanResponse:
        """Match refund transactions back to their original expense purchases."""
        if payload.refund_transaction_id is not None:
            single_refund = await self.tx_repo.get_by_id_for_user(
                payload.refund_transaction_id,
                user.id,
                include_sources=True,
                include_account=False,
            )
            if single_refund is None:
                raise NotFoundError("Refund transaction not found")
            refunds = [single_refund]
        else:
            refunds, _ = await self.tx_repo.list_by_user(
                user.id,
                kind=TransactionKind.REFUND,
                direction=TransactionDirection.CREDIT,
                limit=payload.limit,
                offset=0,
            )

        expenses, _ = await self.tx_repo.list_by_user(
            user.id,
            kind=TransactionKind.EXPENSE,
            direction=TransactionDirection.DEBIT,
            limit=500,
            offset=0,
        )

        lookback = timedelta(days=payload.lookback_days)
        created_matches: list[TransactionMatchResponse] = []
        auto_confirmed = 0
        suggested = 0
        unmatched = 0

        for refund in refunds:
            best_purchase: Transaction | None = None
            best_score = Decimal("0.000")
            best_rule = ""
            best_reason = ""
            best_evidence: dict[str, Any] = {}
            best_auto = False

            for purchase in expenses:
                if purchase.id == refund.id or purchase.currency != refund.currency:
                    continue
                if purchase.occurred_at > refund.occurred_at:
                    continue
                if (refund.occurred_at - purchase.occurred_at) > lookback:
                    continue
                if refund.amount > purchase.amount:
                    continue
                if (
                    await self.match_repo.exists_transaction_pair(
                        user.id, purchase.id, refund.id
                    )
                    is not None
                ):
                    continue

                same_merchant_id = (
                    purchase.merchant_id is not None
                    and refund.merchant_id is not None
                    and purchase.merchant_id == refund.merchant_id
                )
                sim = (
                    1.0
                    if same_merchant_id
                    else compute_merchant_similarity(purchase.merchant_name, refund.merchant_name)
                )
                if sim is not None and sim < 0.3:
                    continue

                same_account = purchase.account_id == refund.account_id
                is_full = refund.amount == purchase.amount
                days_diff = round(
                    (refund.occurred_at - purchase.occurred_at).total_seconds() / 86400.0,
                    2,
                )
                evidence_data: dict[str, Any] = {
                    "match_category": "refund",
                    "is_full_refund": is_full,
                    "original_amount": str(purchase.amount),
                    "refund_amount": str(refund.amount),
                    "net_amount": str(purchase.amount - refund.amount),
                    "days_after_purchase": days_diff,
                    "same_account": same_account,
                    "merchant_similarity": round(sim, 3) if sim is not None else None,
                }

                if is_full and same_account and sim is not None and sim >= 0.8 and days_diff <= 14:
                    score = Decimal("0.940")
                    rule = "refund_full_match"
                    reason = "Full refund matching original purchase account, merchant, and amount"
                    eligible_auto = True
                elif not is_full and sim is not None and sim >= 0.8:
                    score = Decimal("0.780")
                    rule = "refund_partial_match"
                    reason = "Partial refund for same merchant requires confirmation"
                    eligible_auto = False
                elif is_full and days_diff <= 14:
                    score = Decimal("0.720")
                    rule = "refund_amount_window"
                    reason = "Exact-amount refund within lookback requires confirmation"
                    eligible_auto = False
                else:
                    score = Decimal("0.620")
                    rule = "refund_partial_candidate"
                    reason = "Potential partial refund candidate requires confirmation"
                    eligible_auto = False

                if score > best_score:
                    best_score = score
                    best_purchase = purchase
                    best_rule = rule
                    best_reason = reason
                    best_evidence = evidence_data
                    best_auto = eligible_auto

            if best_purchase is None:
                unmatched += 1
                continue

            now = datetime.now(UTC)
            if best_auto and payload.auto_confirm:
                status_val = MatchStatus.AUTO_CONFIRMED
                decided_at: datetime | None = now
                best_purchase.status = TransactionStatus.RECONCILED
                refund.status = TransactionStatus.RECONCILED
                auto_confirmed += 1
            else:
                status_val = MatchStatus.SUGGESTED
                decided_at = None
                suggested += 1

            match = TransactionMatch(
                user_id=user.id,
                transaction_id=best_purchase.id,
                matched_transaction_id=refund.id,
                status=status_val,
                confidence=best_score,
                match_rule=best_rule,
                evidence=best_evidence,
                reason=best_reason,
                decided_at=decided_at,
            )
            await self.match_repo.add(match)
            created_matches.append(_serialize_match(match))

        await self.tx_repo.flush()
        return RefundMatchScanResponse(
            scanned_refunds=len(refunds),
            auto_confirmed=auto_confirmed,
            suggested=suggested,
            unmatched=unmatched,
            matches=created_matches,
        )

    async def detect_cross_source_duplicates(
        self,
        user: User,
        payload: DuplicateScanRequest,
    ) -> DuplicateScanResponse:
        """Scan stored transactions to find unmerged duplicates across distinct sources."""
        rows, _ = await self.tx_repo.list_by_user(
            user.id,
            account_id=payload.account_id,
            limit=payload.limit,
            offset=0,
        )
        # Sort oldest first so older entry acts as canonical keeper.
        ordered = sorted(
            [row for row in rows if row.status != TransactionStatus.PENDING],
            key=lambda item: (item.occurred_at, item.created_at),
        )
        window = timedelta(hours=payload.window_hours)
        removed_ids: set[uuid.UUID] = set()
        matches: list[TransactionMatchResponse] = []
        auto_confirmed = 0
        suggested = 0

        for idx, keeper in enumerate(ordered):
            if keeper.id in removed_ids:
                continue
            keeper_sources = await self.source_repo.list_by_transaction(keeper.id, user.id)
            keeper_types = {src.source_type for src in keeper_sources}
            keeper_refs = {
                src.reference_number.strip().lower()
                for src in keeper_sources
                if src.reference_number
            }

            for candidate in ordered[idx + 1 :]:
                if candidate.id in removed_ids:
                    continue
                if candidate.occurred_at - keeper.occurred_at > window:
                    break
                if (
                    candidate.account_id != keeper.account_id
                    or candidate.direction != keeper.direction
                    or candidate.currency != keeper.currency
                    or candidate.amount != keeper.amount
                ):
                    continue
                if (
                    await self.match_repo.exists_transaction_pair(
                        user.id, keeper.id, candidate.id
                    )
                    is not None
                ):
                    continue

                cand_sources = await self.source_repo.list_by_transaction(candidate.id, user.id)
                cand_types = {src.source_type for src in cand_sources}
                cand_refs = {
                    src.reference_number.strip().lower()
                    for src in cand_sources
                    if src.reference_number
                }

                shared_refs = keeper_refs & cand_refs
                sim = compute_merchant_similarity(keeper.merchant_name, candidate.merchant_name)
                if not shared_refs and sim is not None and sim < 0.3:
                    continue

                hours_diff = round(
                    abs((candidate.occurred_at - keeper.occurred_at).total_seconds()) / 3600.0,
                    2,
                )
                distinct_channels = bool(keeper_types and cand_types and keeper_types != cand_types)
                evidence_data: dict[str, Any] = {
                    "match_category": "duplicate_across_sources",
                    "shared_reference": sorted(shared_refs)[0] if shared_refs else None,
                    "merchant_similarity": round(sim, 3) if sim is not None else None,
                    "hours_diff": hours_diff,
                    "distinct_source_channels": distinct_channels,
                }

                if shared_refs:
                    score = Decimal("0.990")
                    rule = "duplicate_reference_exact"
                    reason = "Shared reference number across separate transaction records"
                    eligible_auto = True
                elif distinct_channels and sim is not None and sim >= 0.8 and hours_diff <= 48:
                    score = Decimal("0.930")
                    rule = "duplicate_across_sources"
                    reason = "Matching amount, merchant, account, and window from distinct sources"
                    eligible_auto = True
                else:
                    score = Decimal("0.740")
                    rule = "duplicate_candidate_review"
                    reason = "Same amount and account within window requires review"
                    eligible_auto = False

                now = datetime.now(UTC)
                if eligible_auto and payload.auto_merge_high_confidence:
                    match = TransactionMatch(
                        user_id=user.id,
                        transaction_id=keeper.id,
                        matched_transaction_id=None,
                        status=MatchStatus.AUTO_CONFIRMED,
                        confidence=score,
                        match_rule=rule,
                        evidence={**evidence_data, "merged_transaction_id": str(candidate.id)},
                        reason=reason,
                        decided_at=now,
                    )
                    await self._consolidate_duplicate_transactions(
                        user_id=user.id,
                        keeper_tx=keeper,
                        duplicate_tx_id=candidate.id,
                    )
                    removed_ids.add(candidate.id)
                    auto_confirmed += 1
                else:
                    match = TransactionMatch(
                        user_id=user.id,
                        transaction_id=keeper.id,
                        matched_transaction_id=candidate.id,
                        status=MatchStatus.SUGGESTED,
                        confidence=score,
                        match_rule=rule,
                        evidence=evidence_data,
                        reason=reason,
                        decided_at=None,
                    )
                    suggested += 1

                await self.match_repo.add(match)
                matches.append(_serialize_match(match))

        return DuplicateScanResponse(
            scanned_transactions=len(ordered),
            auto_confirmed=auto_confirmed,
            suggested=suggested,
            matches=matches,
        )

    async def match_pending_to_settled(
        self,
        user: User,
        payload: PendingToSettledScanRequest,
    ) -> PendingToSettledScanResponse:
        """Match pending manual/auth transactions against posted settled transactions."""
        pending_rows, _ = await self.tx_repo.list_by_user(
            user.id,
            account_id=payload.account_id,
            status=TransactionStatus.PENDING,
            limit=payload.limit,
            offset=0,
        )
        posted_rows, _ = await self.tx_repo.list_by_user(
            user.id,
            account_id=payload.account_id,
            status=TransactionStatus.POSTED,
            limit=500,
            offset=0,
        )

        window = timedelta(hours=payload.window_hours)
        tolerance_ratio = payload.amount_tolerance_pct / Decimal("100")
        consumed_pending: set[uuid.UUID] = set()
        matches: list[TransactionMatchResponse] = []
        auto_confirmed = 0
        suggested = 0

        for pending in pending_rows:
            if pending.id in consumed_pending:
                continue
            best_settled: Transaction | None = None
            best_score = Decimal("0.000")
            best_rule = ""
            best_reason = ""
            best_evidence: dict[str, Any] = {}
            best_auto = False

            for settled in posted_rows:
                if (
                    settled.id == pending.id
                    or settled.account_id != pending.account_id
                    or settled.direction != pending.direction
                    or settled.currency != pending.currency
                ):
                    continue
                time_delta = abs(settled.occurred_at - pending.occurred_at)
                if time_delta > window:
                    continue
                hours_diff = time_delta.total_seconds() / 3600.0
                if (
                    await self.match_repo.exists_transaction_pair(
                        user.id, settled.id, pending.id
                    )
                    is not None
                ):
                    continue

                amount_diff = abs(settled.amount - pending.amount)
                max_allowed_diff = settled.amount * tolerance_ratio
                if amount_diff > max_allowed_diff:
                    continue

                sim = compute_merchant_similarity(pending.merchant_name, settled.merchant_name)
                if sim is not None and sim < 0.3:
                    continue

                is_exact_amount = amount_diff == Decimal("0.00")
                evidence_data: dict[str, Any] = {
                    "match_category": "pending_to_settled",
                    "pending_amount": str(pending.amount),
                    "settled_amount": str(settled.amount),
                    "amount_diff": str(amount_diff),
                    "hours_diff": round(hours_diff, 2),
                    "merchant_similarity": round(sim, 3) if sim is not None else None,
                }

                if is_exact_amount and sim is not None and sim >= 0.8 and hours_diff <= 48:
                    score = Decimal("0.950")
                    rule = "pending_to_settled_exact"
                    reason = (
                        "Pending transaction matches settled entry on account, amount, merchant"
                    )
                    eligible_auto = True
                elif (
                    is_exact_amount
                    and hours_diff <= 48
                    and pending.payment_method == settled.payment_method
                ):
                    score = Decimal("0.840")
                    rule = "pending_to_settled_method_window"
                    reason = "Pending and settled match on account, method, and amount"
                    eligible_auto = False
                else:
                    score = Decimal("0.720")
                    rule = "pending_to_settled_review"
                    reason = (
                        "Pending authorization within settlement tolerance requires confirmation"
                    )
                    eligible_auto = False

                if score > best_score:
                    best_score = score
                    best_settled = settled
                    best_rule = rule
                    best_reason = reason
                    best_evidence = evidence_data
                    best_auto = eligible_auto

            if best_settled is None:
                continue

            now = datetime.now(UTC)
            if best_auto and payload.auto_confirm_exact:
                match = TransactionMatch(
                    user_id=user.id,
                    transaction_id=best_settled.id,
                    matched_transaction_id=None,
                    status=MatchStatus.AUTO_CONFIRMED,
                    confidence=best_score,
                    match_rule=best_rule,
                    evidence={**best_evidence, "merged_pending_id": str(pending.id)},
                    reason=best_reason,
                    decided_at=now,
                )
                await self._consolidate_duplicate_transactions(
                    user_id=user.id,
                    keeper_tx=best_settled,
                    duplicate_tx_id=pending.id,
                )
                consumed_pending.add(pending.id)
                auto_confirmed += 1
            else:
                match = TransactionMatch(
                    user_id=user.id,
                    transaction_id=best_settled.id,
                    matched_transaction_id=pending.id,
                    status=MatchStatus.SUGGESTED,
                    confidence=best_score,
                    match_rule=best_rule,
                    evidence=best_evidence,
                    reason=best_reason,
                    decided_at=None,
                )
                suggested += 1

            await self.match_repo.add(match)
            matches.append(_serialize_match(match))

        return PendingToSettledScanResponse(
            scanned_pending=len(pending_rows),
            auto_confirmed=auto_confirmed,
            suggested=suggested,
            matches=matches,
        )

    async def reconcile_statement_lines(
        self,
        user: User,
        statement_id: uuid.UUID,
        payload: StatementReconcileLinesRequest,
    ) -> StatementReconcileLinesResponse:
        """Reconcile extracted bank or credit card statement lines against ledger transactions."""
        statement = await self.statement_repo.get_by_id_for_user(
            statement_id,
            user.id,
            include_account=False,
        )
        if statement is None:
            raise NotFoundError("Statement not found")

        src_type = (
            TransactionSourceType.CARD_STATEMENT_LINE
            if statement.statement_type == StatementType.CREDIT_CARD
            else TransactionSourceType.BANK_STATEMENT_LINE
        )
        default_pm = (
            PaymentMethod.CREDIT_CARD
            if statement.statement_type == StatementType.CREDIT_CARD
            else PaymentMethod.BANK_TRANSFER
        )

        matched_auto = 0
        suggested = 0
        created_transactions = 0
        unmatched = 0
        line_outcomes: list[StatementLineOutcome] = []

        for line in payload.lines:
            ext_ref = line.external_ref.strip()
            existing_src = await self.source_repo.get_by_user_source_ref(
                user.id,
                source_type=src_type,
                external_ref=ext_ref,
            )
            if existing_src is not None:
                matched_auto += 1
                line_outcomes.append(
                    StatementLineOutcome(
                        external_ref=ext_ref,
                        outcome="already_linked",
                        canonical_transaction_id=existing_src.transaction_id,
                    )
                )
                continue

            candidates = await self.tx_repo.find_duplicate_candidates(
                user.id,
                amount=line.amount,
                occurred_at=line.occurred_at,
                window_hours=payload.window_hours,
                account_id=statement.account_id,
            )
            compatible = [
                cand
                for cand in candidates
                if cand.direction == line.direction and cand.currency == line.currency
            ]

            if compatible:
                eval_res = await self.evaluate_candidate(
                    user,
                    CandidateMatchEvaluateRequest(
                        account_id=statement.account_id,
                        amount=line.amount,
                        currency=line.currency,
                        occurred_at=line.occurred_at,
                        merchant_name=line.merchant_name,
                        reference_number=line.reference_number,
                        payment_method=(line.payment_method or default_pm).value,
                        source_type=src_type,
                        external_ref=ext_ref,
                        statement_id=statement.id,
                        raw_text=line.description or None,
                        window_hours=payload.window_hours,
                        auto_attach_on_high_confidence=True,
                    ),
                )
                if eval_res.outcome == "auto_confirmed":
                    matched_auto += 1
                    line_outcomes.append(
                        StatementLineOutcome(
                            external_ref=ext_ref,
                            outcome="matched_auto",
                            canonical_transaction_id=eval_res.canonical_transaction_id,
                            match_id=eval_res.match.id if eval_res.match else None,
                        )
                    )
                    continue
                if eval_res.outcome == "suggested":
                    suggested += 1
                    line_outcomes.append(
                        StatementLineOutcome(
                            external_ref=ext_ref,
                            outcome="suggested",
                            canonical_transaction_id=eval_res.canonical_transaction_id,
                            match_id=eval_res.match.id if eval_res.match else None,
                        )
                    )
                    continue

            if payload.create_missing_transactions:
                new_tx = Transaction(
                    id=uuid.uuid4(),
                    user_id=user.id,
                    account_id=statement.account_id,
                    direction=line.direction,
                    kind=(
                        TransactionKind.EXPENSE
                        if line.direction == TransactionDirection.DEBIT
                        else TransactionKind.INCOME
                    ),
                    amount=line.amount,
                    currency=line.currency,
                    occurred_at=line.occurred_at,
                    merchant_name=line.merchant_name,
                    description=line.description,
                    payment_method=line.payment_method or default_pm,
                    status=TransactionStatus.RECONCILED,
                )
                await self.tx_repo.add(new_tx)
                new_src = TransactionSource(
                    user_id=user.id,
                    transaction_id=new_tx.id,
                    statement_id=statement.id,
                    source_type=src_type,
                    external_ref=ext_ref,
                    is_primary=True,
                    raw_text=line.description or None,
                    extracted_amount=line.amount,
                    extracted_currency=line.currency,
                    extracted_at=line.occurred_at,
                    reference_number=line.reference_number,
                    confidence=Decimal("1.000"),
                )
                await self.source_repo.add(new_src)
                created_transactions += 1
                line_outcomes.append(
                    StatementLineOutcome(
                        external_ref=ext_ref,
                        outcome="created",
                        canonical_transaction_id=new_tx.id,
                    )
                )
            else:
                unmatched += 1
                line_outcomes.append(
                    StatementLineOutcome(
                        external_ref=ext_ref,
                        outcome="unmatched",
                    )
                )

        stmt_svc = StatementService(self.session)
        stmt_svc.statement_repo = self.statement_repo
        balance_reconciliation = await stmt_svc.reconcile_statement(user, statement.id)

        return StatementReconcileLinesResponse(
            statement_id=statement.id,
            total_lines=len(payload.lines),
            matched_auto=matched_auto,
            suggested=suggested,
            created_transactions=created_transactions,
            unmatched=unmatched,
            line_outcomes=line_outcomes,
            balance_reconciliation=balance_reconciliation,
        )

    async def get_review_queue(
        self,
        user: User,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> MatchReviewQueueResponse:
        """List uncertain matches awaiting human confirmation or rejection."""
        rows, total = await self.match_repo.list_by_user(
            user.id,
            status=MatchStatus.SUGGESTED,
            limit=limit,
            offset=offset,
        )
        items = [
            ReviewQueueItem(
                match=_serialize_match(row),
                transaction=_snapshot_tx(row.transaction),
                matched_transaction=_snapshot_tx(row.matched_transaction),
            )
            for row in rows
        ]
        return MatchReviewQueueResponse(
            items=items,
            total=total,
            limit=limit,
            offset=offset,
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
        """Confirm a suggested match, preserving refunds or consolidating duplicates."""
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

        is_refund_link = match.match_rule.startswith("refund_")
        if match.matched_transaction_id is not None:
            if is_refund_link:
                # Refund links connect two real transactions; both remain in the ledger.
                refund_tx = await self.tx_repo.get_by_id_for_user(
                    match.matched_transaction_id,
                    user.id,
                    include_sources=False,
                    include_account=False,
                )
                if refund_tx is not None:
                    refund_tx.status = TransactionStatus.RECONCILED
                tx.status = TransactionStatus.RECONCILED
                await self.tx_repo.flush()
            else:
                dup_id = match.matched_transaction_id
                match.matched_transaction_id = None
                match.evidence = {**match.evidence, "merged_transaction_id": str(dup_id)}
                await self._consolidate_duplicate_transactions(
                    user_id=user.id,
                    keeper_tx=tx,
                    duplicate_tx_id=dup_id,
                )
        elif tx.status == TransactionStatus.PENDING or match.statement_id is not None:
            tx.status = TransactionStatus.RECONCILED
            await self.tx_repo.flush()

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
