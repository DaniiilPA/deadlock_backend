from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.core.utils import calculate_project_progress, ensure_utc


@dataclass
class FakeSchedule:
    base_start_date: datetime
    base_end_date: datetime
    status: str


def test_ensure_utc_handles_none_naive_and_offset():
    assert ensure_utc(None) is None

    naive = datetime(2026, 5, 1, 12, 0, 0)
    assert ensure_utc(naive) == datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)

    msk = timezone(timedelta(hours=3))
    aware_msk = datetime(2026, 5, 1, 15, 0, 0, tzinfo=msk)
    assert ensure_utc(aware_msk) == datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)


def test_calculate_project_progress_empty_and_zero_duration():
    now = datetime(2026, 5, 10, tzinfo=timezone.utc)
    assert calculate_project_progress([], now) == (0.0, 0.0)

    zero_stage = [FakeSchedule(now, now, "COMPLETED")]
    assert calculate_project_progress(zero_stage, now) == (0.0, 0.0)


def test_calculate_project_progress_all_completed():
    t0 = datetime(2026, 5, 1, tzinfo=timezone.utc)
    schedules = [
        FakeSchedule(t0, t0 + timedelta(days=5), "COMPLETED"),
        FakeSchedule(t0 + timedelta(days=5), t0 + timedelta(days=10), "COMPLETED"),
    ]
    physical, elapsed = calculate_project_progress(schedules, t0 + timedelta(days=10))
    assert physical == 100.0
    assert elapsed == 100.0


def test_calculate_project_progress_caps_active_stage_at_95_percent():
    t0 = datetime(2026, 5, 1, tzinfo=timezone.utc)
    schedules = [
        FakeSchedule(t0, t0 + timedelta(days=10), "COMPLETED"),
        FakeSchedule(t0 + timedelta(days=10), t0 + timedelta(days=20), "IN_PROGRESS"),
    ]
    # Way past stage 2 end date: active stage contribution must be capped at 95% of its duration
    # Earned = 10 + 9.5 = 19.5 out of 20 => 97.5%
    physical, elapsed = calculate_project_progress(schedules, t0 + timedelta(days=30))
    assert physical == 97.5
    assert elapsed == 150.0


def test_calculate_project_progress_before_start():
    t0 = datetime(2026, 5, 10, tzinfo=timezone.utc)
    schedules = [
        FakeSchedule(t0, t0 + timedelta(days=10), "IN_PROGRESS"),
    ]
    physical, elapsed = calculate_project_progress(schedules, t0 - timedelta(days=2))
    assert physical == 0.0
    assert elapsed == 0.0


def test_calculate_project_progress_only_first_active_stage_contributes():
    t0 = datetime(2026, 5, 1, tzinfo=timezone.utc)
    schedules = [
        FakeSchedule(t0, t0 + timedelta(days=10), "IN_PROGRESS"),
        FakeSchedule(t0, t0 + timedelta(days=10), "DELAYED"),
    ]
    # Halfway through stage 1: 5 / 20 = 25.0% (stage 2 is ignored for current_stage_contributed_seconds)
    physical, elapsed = calculate_project_progress(schedules, t0 + timedelta(days=5))
    assert physical == 25.0
    assert elapsed == 50.0
