"""Unit tests for Phase 4 Batch 5 recurring cadence math and pattern helpers."""

from datetime import date

from app.models.scheduled_spend import RecurrenceFrequency
from app.services.scheduled_spend_service import (
    _advance_date,
    _compute_next_due_date,
    _infer_frequency,
    _strip_temporal_tokens,
)


class TestRecurringHelpers:
    """Validate calendar cadence arithmetic, frequency detection, and narration grouping."""

    def test_advance_date_handles_month_end_and_leap_years(self) -> None:
        assert _advance_date(date(2026, 1, 31), RecurrenceFrequency.MONTHLY) == date(2026, 2, 28)
        assert _advance_date(date(2024, 1, 31), RecurrenceFrequency.MONTHLY) == date(2024, 2, 29)
        assert _advance_date(date(2026, 3, 1), RecurrenceFrequency.QUARTERLY) == date(2026, 6, 1)
        assert _advance_date(date(2026, 3, 1), RecurrenceFrequency.YEARLY) == date(2027, 3, 1)

    def test_compute_next_due_date_rolls_forward_to_as_of(self) -> None:
        due = _compute_next_due_date(
            date(2026, 1, 5),
            RecurrenceFrequency.MONTHLY,
            as_of=date(2026, 4, 10),
        )
        assert due == date(2026, 5, 5)

    def test_infer_frequency_supports_standard_cadences_and_rejects_noise(self) -> None:
        assert _infer_frequency([7, 7, 7]) == (RecurrenceFrequency.WEEKLY, 0)
        assert _infer_frequency([30, 28, 31]) == (RecurrenceFrequency.MONTHLY, 2)
        assert _infer_frequency([91, 90]) == (RecurrenceFrequency.QUARTERLY, 1)
        assert _infer_frequency([365, 366]) == (RecurrenceFrequency.YEARLY, 1)
        assert _infer_frequency([10, 45, 19]) is None

    def test_strip_temporal_tokens_groups_monthly_narrations(self) -> None:
        assert _strip_temporal_tokens("House Rent Feb 2026") == "House Rent"
        assert _strip_temporal_tokens("House Rent March 2026") == "House Rent"
