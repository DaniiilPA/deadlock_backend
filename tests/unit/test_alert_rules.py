from app.core.alert_rules import (
    RED_SEVERITY_BONUS,
    TRIGGER_PRIORITY,
    aggregate_summary,
    reconcile_violations,
    violation_priority,
)


def test_violation_priority_ordering_and_red_boost():
    assert violation_priority({"type": "WORK_OFF_SCHEDULE", "severity": "YELLOW"}) == 100
    assert (
        violation_priority({"type": "WORK_OFF_SCHEDULE", "severity": "RED"})
        == 100 + RED_SEVERITY_BONUS
    )
    assert (
        violation_priority({"type": "EQUIPMENT_DEFICIT", "severity": "RED"})
        == 80 + RED_SEVERITY_BONUS
    )
    assert violation_priority({"type": "EQUIPMENT_IDLE", "severity": "YELLOW"}) == 60
    assert violation_priority({"type": "EQUIPMENT_MISMATCH", "severity": "YELLOW"}) == 40
    assert violation_priority({"type": "EQUIPMENT_SURPLUS", "severity": "YELLOW"}) == 20
    assert violation_priority({"type": "UNKNOWN_TYPE", "severity": "YELLOW"}) == 0
    assert violation_priority({}) == 0
    assert TRIGGER_PRIORITY["WORK_OFF_SCHEDULE"] > TRIGGER_PRIORITY["EQUIPMENT_DEFICIT"]
    # Any RED violation must outrank any YELLOW violation regardless of base trigger type
    assert violation_priority({"type": "EQUIPMENT_IDLE", "severity": "RED"}) > violation_priority(
        {"type": "EQUIPMENT_DEFICIT", "severity": "YELLOW"}
    )


def test_reconcile_violations_preserves_timestamps_and_sticky_red():
    old = [
        {
            "type": "EQUIPMENT_DEFICIT",
            "schedule_id": "sched-1",
            "severity": "RED",
            "created_at": "2026-01-01T08:00:00+00:00",
            "yellow_escalated_at": "2026-01-01T10:00:00+00:00",
            "frame_id": "frame-old",
        },
        {
            "type": "EQUIPMENT_SURPLUS",
            "schedule_id": "sched-1",
            "severity": "YELLOW",
            "created_at": "2026-01-01T08:30:00+00:00",
            "yellow_escalated_at": None,
            "frame_id": "frame-old",
        },
    ]
    new = [
        {
            "type": "EQUIPMENT_DEFICIT",
            "schedule_id": "sched-1",
            "severity": "YELLOW",
            "created_at": "2026-01-01T12:00:00+00:00",
            "frame_id": "frame-new",
        },
        {
            "type": "EQUIPMENT_IDLE",
            "schedule_id": "sched-2",
            "severity": "YELLOW",
            "created_at": "2026-01-01T12:00:00+00:00",
            "frame_id": "frame-new",
        },
    ]

    merged = reconcile_violations(old, new)

    assert len(merged) == 2
    deficit = next(v for v in merged if v["type"] == "EQUIPMENT_DEFICIT")
    idle = next(v for v in merged if v["type"] == "EQUIPMENT_IDLE")

    assert deficit["severity"] == "RED"
    assert deficit["created_at"] == "2026-01-01T08:00:00+00:00"
    assert deficit["yellow_escalated_at"] == "2026-01-01T10:00:00+00:00"
    # Original evidence frame is preserved so repeated 6s ticks don't pin every frame to disk
    assert deficit["frame_id"] == "frame-old"

    assert idle["severity"] == "YELLOW"
    assert idle["created_at"] == "2026-01-01T12:00:00+00:00"


def test_aggregate_summary_empty():
    assert aggregate_summary([]) == {}


def test_aggregate_summary_picks_highest_priority_and_earliest_yellow_escalation():
    violations = [
        {
            "type": "EQUIPMENT_SURPLUS",
            "severity": "YELLOW",
            "schedule_id": "s1",
            "frame_id": "f1",
            "escalate_at": "2026-01-01T15:00:00+00:00",
        },
        {
            "type": "EQUIPMENT_DEFICIT",
            "severity": "RED",
            "schedule_id": "s2",
            "frame_id": "f2",
            "escalate_at": "2026-01-01T11:00:00+00:00",
        },
        {
            "type": "EQUIPMENT_IDLE",
            "severity": "YELLOW",
            "schedule_id": "s3",
            "frame_id": "f3",
            "escalate_at": "2026-01-01T13:00:00+00:00",
        },
    ]

    summary = aggregate_summary(violations)

    assert summary == {
        "severity": "RED",
        "trigger_type": "EQUIPMENT_DEFICIT",
        "schedule_id": "s2",
        "frame_id": "f2",
        "escalate_at": "2026-01-01T13:00:00+00:00",
    }


def test_aggregate_summary_only_red_has_no_escalate_at():
    violations = [
        {
            "type": "WORK_OFF_SCHEDULE",
            "severity": "RED",
            "schedule_id": None,
            "frame_id": "f9",
            "escalate_at": None,
        }
    ]
    summary = aggregate_summary(violations)
    assert summary["severity"] == "RED"
    assert summary["trigger_type"] == "WORK_OFF_SCHEDULE"
    assert summary["escalate_at"] is None


def test_reconcile_violations_preserves_unresolved_red_when_absent_from_new():
    old = [
        {
            "type": "EQUIPMENT_DEFICIT",
            "schedule_id": "sched-1",
            "severity": "RED",
            "created_at": "2026-01-01T08:00:00+00:00",
            "yellow_escalated_at": "2026-01-01T10:00:00+00:00",
            "frame_id": "frame-red",
        },
        {
            "type": "EQUIPMENT_IDLE",
            "schedule_id": "sched-1",
            "severity": "YELLOW",
            "created_at": "2026-01-01T09:00:00+00:00",
            "yellow_escalated_at": None,
            "frame_id": "frame-idle",
        },
    ]
    new = [
        {
            "type": "EQUIPMENT_SURPLUS",
            "schedule_id": "sched-1",
            "severity": "YELLOW",
            "created_at": "2026-01-01T12:00:00+00:00",
            "frame_id": "frame-new",
            "escalate_at": "2026-01-02T12:00:00+00:00",
        }
    ]

    merged = reconcile_violations(old, new)
    types = {v["type"] for v in merged}
    # Old YELLOW idle disappears, new YELLOW surplus is added, unresolved RED deficit stays!
    assert types == {"EQUIPMENT_SURPLUS", "EQUIPMENT_DEFICIT"}
    summary = aggregate_summary(merged)
    assert summary["severity"] == "RED"
    assert summary["trigger_type"] == "EQUIPMENT_DEFICIT"


def test_reconcile_violations_preserves_original_escalate_at_deadline():
    old = [
        {
            "type": "EQUIPMENT_DEFICIT",
            "schedule_id": "sched-1",
            "severity": "YELLOW",
            "created_at": "2026-01-01T08:00:00+00:00",
            "escalate_at": "2026-01-02T08:00:00+00:00",
            "yellow_escalated_at": None,
            "frame_id": "frame-1",
        }
    ]
    new = [
        {
            "type": "EQUIPMENT_DEFICIT",
            "schedule_id": "sched-1",
            "severity": "YELLOW",
            "created_at": "2026-01-01T10:00:00+00:00",
            "escalate_at": "2026-01-02T10:00:00+00:00",
            "yellow_escalated_at": None,
            "frame_id": "frame-2",
        }
    ]

    merged = reconcile_violations(old, new)
    assert len(merged) == 1
    assert merged[0]["created_at"] == "2026-01-01T08:00:00+00:00"
    assert merged[0]["escalate_at"] == "2026-01-02T08:00:00+00:00"
    assert merged[0]["frame_id"] == "frame-1"
