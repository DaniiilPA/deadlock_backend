from datetime import datetime, timezone

ACTIVE_STAGE_PROGRESS_CAP: float = 0.95


def ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def calculate_project_progress(schedules: list, now: datetime) -> tuple[float, float]:
    if not schedules:
        return 0.0, 0.0

    now_utc = ensure_utc(now) or datetime.now(timezone.utc)
    total_planned_seconds = 0.0
    completed_seconds = 0.0
    current_stage_contributed_seconds = 0.0

    starts: list[datetime] = []
    ends: list[datetime] = []

    for s in schedules:
        start = ensure_utc(s.base_start_date)
        end = ensure_utc(s.base_end_date)
        if start is None or end is None:
            continue
        starts.append(start)
        ends.append(end)
        duration = max((end - start).total_seconds(), 0.0)
        total_planned_seconds += duration

        if s.status == "COMPLETED":
            completed_seconds += duration
        elif s.status in ("IN_PROGRESS", "DELAYED") and current_stage_contributed_seconds == 0.0:
            if now_utc > start:
                spent = (now_utc - start).total_seconds()
                current_stage_contributed_seconds = max(
                    min(spent, duration * ACTIVE_STAGE_PROGRESS_CAP), 0.0
                )

    if total_planned_seconds == 0.0:
        return 0.0, 0.0

    earned_seconds = completed_seconds + current_stage_contributed_seconds
    physical_progress = round(min((earned_seconds / total_planned_seconds) * 100.0, 100.0), 1)

    first_start = min(starts)
    last_end = max(ends)
    calendar_total = max((last_end - first_start).total_seconds(), 0.0)

    time_elapsed = 0.0
    if calendar_total > 0.0 and now_utc > first_start:
        spent_calendar = (now_utc - first_start).total_seconds()
        time_elapsed = round((spent_calendar / calendar_total) * 100.0, 1)

    return physical_progress, time_elapsed
