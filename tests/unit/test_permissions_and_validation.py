from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest
from pydantic import ValidationError

from app.core.permissions import has_project_access
from app.core.url_safety import UnsafeStreamURLError, validate_camera_stream_url
from app.schemas import (
    AlertResolveRequest,
    CascadeShiftRequest,
    OrangeStatusReportCreate,
    ProjectCreate,
    ProjectUpdate,
    ScheduleCompleteEarlyRequest,
    SpecialStatusCloseRequest,
    StageSyncItem,
)


def test_has_project_access_enforces_active_global_qualifications():
    # Admin always allowed
    assert has_project_access(["admin"], is_creator=False, assignment_role=None)
    assert has_project_access(
        ["admin"], is_creator=False, assignment_role=None, allowed_project_roles=("engineer",)
    )

    # Creator retains access only for roles they still hold globally
    assert has_project_access(["engineer"], is_creator=True, assignment_role=None)
    assert has_project_access(
        ["engineer"], is_creator=True, assignment_role=None, allowed_project_roles=("engineer",)
    )
    assert not has_project_access(
        ["foreman"], is_creator=True, assignment_role=None, allowed_project_roles=("engineer",)
    )
    assert not has_project_access(["user"], is_creator=True, assignment_role=None)
    assert not has_project_access(
        ["user"], is_creator=True, assignment_role=None, allowed_project_roles=("engineer",)
    )

    # Assigned user must still hold global qualification AND match allowed project role
    assert has_project_access(
        ["engineer"], is_creator=False, assignment_role="engineer", allowed_project_roles=("engineer",)
    )
    assert not has_project_access(
        ["user"], is_creator=False, assignment_role="engineer"
    )
    assert not has_project_access(
        ["user"], is_creator=False, assignment_role="engineer", allowed_project_roles=("engineer",)
    )
    assert not has_project_access(
        ["foreman", "engineer"],
        is_creator=False,
        assignment_role="foreman",
        allowed_project_roles=("engineer",),
    )

    # Outsider denied
    assert not has_project_access(["engineer"], is_creator=False, assignment_role=None)


def test_camera_stream_url_enforces_1024_char_db_limit():
    base = "https://example.com/"
    ok_url = base + "a" * (1024 - len(base))
    assert validate_camera_stream_url(ok_url, resolve_dns=False) == ok_url

    too_long = base + "a" * (1025 - len(base))
    with pytest.raises(UnsafeStreamURLError):
        validate_camera_stream_url(too_long, resolve_dns=False)


def test_stage8_schema_validation_bounds():
    now = datetime.now(timezone.utc)

    # OrangeStatusReportCreate bounds (Numeric(10, 2) non-negative)
    ok_report = OrangeStatusReportCreate(
        is_plan_caught_up=False, time_lost_hours=Decimal("12.50")
    )
    assert ok_report.time_lost_hours == Decimal("12.50")
    assert OrangeStatusReportCreate(
        is_plan_caught_up=True, time_lost_hours=Decimal("0")
    ).time_lost_hours == Decimal("0")

    for bad_hours in (Decimal("-0.01"), Decimal("100000000.00"), Decimal("1.234")):
        with pytest.raises(ValidationError):
            OrangeStatusReportCreate(is_plan_caught_up=False, time_lost_hours=bad_hours)

    # CascadeShiftRequest: non-zero bounded shift_days and non-blank reason
    for bad_days in (0, 3651, -3651):
        with pytest.raises(ValidationError):
            CascadeShiftRequest(
                from_schedule_id=uuid.uuid4(),
                shift_days=bad_days,
                reason_comment="Reason",
            )
    with pytest.raises(ValidationError):
        CascadeShiftRequest(
            from_schedule_id=uuid.uuid4(),
            shift_days=2,
            reason_comment="   ",
        )

    # StageSyncItem: end > start, non-blank <= 255 names, sequence_order >= 1
    with pytest.raises(ValidationError):
        StageSyncItem(
            stage_name="Stage",
            substage_name="Sub",
            sequence_order=1,
            base_start_date=now,
            base_end_date=now,
        )
    with pytest.raises(ValidationError):
        StageSyncItem(
            stage_name="A" * 256,
            substage_name="Sub",
            sequence_order=1,
            base_start_date=now,
            base_end_date=now + timedelta(days=1),
        )
    with pytest.raises(ValidationError):
        StageSyncItem(
            stage_name="Stage",
            substage_name="Sub",
            sequence_order=0,
            base_start_date=now,
            base_end_date=now + timedelta(days=1),
        )

    # Legal comments cannot be whitespace-only
    with pytest.raises(ValidationError):
        AlertResolveRequest(action_taken="FALSE_ALARM", engineer_comment="   ")
    with pytest.raises(ValidationError):
        SpecialStatusCloseRequest(close_comment=" \t\n ")
    with pytest.raises(ValidationError):
        ScheduleCompleteEarlyRequest(actual_end_date=now, foreman_comment="   ")

    # Project name/address bounds
    with pytest.raises(ValidationError):
        ProjectCreate(name="   ", address="Addr", type_id=uuid.uuid4())
    with pytest.raises(ValidationError):
        ProjectCreate(name="X" * 256, address="Addr", type_id=uuid.uuid4())
    with pytest.raises(ValidationError):
        ProjectUpdate(name="X" * 256)
