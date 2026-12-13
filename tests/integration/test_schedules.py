from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import select

from app.db.models import (
    Alert,
    AuditTrail,
    EquipmentType,
    Project,
    ProjectAssignment,
    ProjectType,
    SpecialStatusWindow,
    StageTemplate,
)
from tests.conftest import auth_headers_for


async def _create_draft_project_with_templates(db_session, admin_id: uuid.UUID):
    for code, name in (("excavator", "Экскаватор"), ("concrete_mixer", "Автобетоносмеситель")):
        existing_eq = await db_session.scalar(
            select(EquipmentType).where(EquipmentType.code == code)
        )
        if not existing_eq:
            db_session.add(EquipmentType(code=code, name=name, ml_class_names=[code]))

    ptype = ProjectType(
        code=f"sched_type_{uuid.uuid4().hex[:6]}",
        name="Детский сад",
        description="Schedule test type",
    )
    db_session.add(ptype)
    await db_session.flush()

    db_session.add_all(
        [
            StageTemplate(
                type_id=ptype.id,
                stage_name="Земляные работы",
                substage_name="Разработка котлована",
                sequence_order=1,
                default_duration_days=5,
                is_critical_path=True,
                allowed_equipment=["dump_truck"],
                default_equipment=[{"equipment_type_code": "excavator", "default_count": 1}],
            ),
            StageTemplate(
                type_id=ptype.id,
                stage_name="Фундамент",
                substage_name="Заливка плиты",
                sequence_order=2,
                default_duration_days=7,
                is_critical_path=True,
                allowed_equipment=["concrete_pump"],
                default_equipment=[{"equipment_type_code": "concrete_mixer", "default_count": 2}],
            ),
        ]
    )

    project = Project(
        name="Kindergarten #7",
        address="Parkovaia 10",
        type_id=ptype.id,
        creator_id=admin_id,
        status="DRAFT",
        schedule_status="DRAFT",
    )
    db_session.add(project)
    await db_session.flush()
    return project


@pytest.mark.integration
async def test_schedule_confirm_validation_and_full_lifecycle_audit_user_id(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    foreman = await make_user(roles=["foreman"])
    engineer = await make_user(roles=["engineer"])

    project = await _create_draft_project_with_templates(db_session, admin.id)
    db_session.add_all(
        [
            ProjectAssignment(
                project_id=project.id, user_id=foreman.id, role_in_project="foreman"
            ),
            ProjectAssignment(
                project_id=project.id, user_id=engineer.id, role_in_project="engineer"
            ),
        ]
    )
    await db_session.flush()

    foreman_headers = auth_headers_for(foreman)
    engineer_headers = auth_headers_for(engineer)

    # Confirming an empty DRAFT schedule must fail with 400
    empty_confirm = await client.post(
        f"/api/v1/projects/{project.id}/schedules/confirm",
        headers=foreman_headers,
    )
    assert empty_confirm.status_code == 400
    assert empty_confirm.json()["error"]["code"] == "INVALID_PROJECT_STATUS"

    # Apply template
    start_dt = datetime.now(timezone.utc) + timedelta(days=1)
    applied = await client.post(
        f"/api/v1/projects/{project.id}/schedules/apply-template",
        json={"start_date": start_dt.isoformat()},
        headers=foreman_headers,
    )
    assert applied.status_code == 200
    assert applied.json()["created_stages_count"] == 2

    # Confirm schedule transitions DRAFT -> ACTIVE
    confirmed = await client.post(
        f"/api/v1/projects/{project.id}/schedules/confirm",
        headers=foreman_headers,
    )
    assert confirmed.status_code == 200

    # Double confirm must fail with 400
    double_confirm = await client.post(
        f"/api/v1/projects/{project.id}/schedules/confirm",
        headers=foreman_headers,
    )
    assert double_confirm.status_code == 400
    assert double_confirm.json()["error"]["code"] == "INVALID_PROJECT_STATUS"

    # Fetch schedules
    sched_resp = await client.get(
        f"/api/v1/projects/{project.id}/schedules", headers=foreman_headers
    )
    assert sched_resp.status_code == 200
    stages = sched_resp.json()
    assert len(stages) == 2
    stage_2_id = stages[1]["id"]

    # Foreman manually starts stage #2 (auto-completing stage #1) -> AuditTrail must record foreman.id
    started = await client.post(
        f"/api/v1/projects/{project.id}/schedules/{stage_2_id}/start",
        headers=foreman_headers,
    )
    assert started.status_code == 200
    assert started.json()["status"] == "IN_PROGRESS"

    # Engineer completes stage #2 early -> AuditTrail must record engineer.id
    completed = await client.post(
        f"/api/v1/projects/{project.id}/schedules/{stage_2_id}/complete-early",
        json={
            "actual_end_date": datetime.now(timezone.utc).isoformat(),
            "foreman_comment": "АОСР подписан",
        },
        headers=engineer_headers,
    )
    assert completed.status_code == 200
    assert completed.json()["status"] == "COMPLETED"

    audits = (
        await db_session.scalars(
            select(AuditTrail).where(AuditTrail.project_id == project.id)
        )
    ).all()
    by_action = {a.action_type: a for a in audits}
    assert by_action["STAGE_AUTO_COMPLETED_ON_NEXT_START"].user_id == foreman.id
    assert by_action["STAGE_STARTED_MANUALLY"].user_id == foreman.id
    assert by_action["STAGE_COMPLETED_EARLY"].user_id == engineer.id


@pytest.mark.integration
async def test_cascade_shift_updates_phantom_and_base_timelines(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    engineer = await make_user(roles=["engineer"])
    project = await _create_draft_project_with_templates(db_session, admin.id)
    db_session.add(
        ProjectAssignment(
            project_id=project.id, user_id=engineer.id, role_in_project="engineer"
        )
    )
    await db_session.flush()

    admin_headers = auth_headers_for(admin)
    eng_headers = auth_headers_for(engineer)

    start_dt = datetime(2026, 6, 1, 8, 0, tzinfo=timezone.utc)
    await client.post(
        f"/api/v1/projects/{project.id}/schedules/apply-template",
        json={"start_date": start_dt.isoformat()},
        headers=admin_headers,
    )
    await client.post(
        f"/api/v1/projects/{project.id}/schedules/confirm",
        headers=admin_headers,
    )
    stages = (
        await client.get(f"/api/v1/projects/{project.id}/schedules", headers=eng_headers)
    ).json()
    first_id = stages[0]["id"]
    orig_base_end = datetime.fromisoformat(stages[0]["base_end_date"])
    orig_phantom_end = datetime.fromisoformat(stages[0]["phantom_end_date"])

    # 1. PHANTOM shift moves phantom dates only
    shift_resp = await client.post(
        f"/api/v1/projects/{project.id}/schedules/cascade-shift",
        json={
            "from_schedule_id": first_id,
            "shift_days": 3,
            "target_timeline": "PHANTOM",
            "reason_comment": "Поставка бетона перенесена",
        },
        headers=eng_headers,
    )
    assert shift_resp.status_code == 200
    assert shift_resp.json()["shifted_stages_count"] == 2

    after_phantom = (
        await client.get(f"/api/v1/projects/{project.id}/schedules", headers=eng_headers)
    ).json()
    assert datetime.fromisoformat(after_phantom[0]["base_end_date"]) == orig_base_end
    assert datetime.fromisoformat(after_phantom[0]["phantom_end_date"]) == orig_phantom_end + timedelta(days=3)

    # 2. BASE shift with close_special_status=True shifts base dates and closes active special status window
    now = datetime.now(timezone.utc)
    alert = Alert(
        project_id=project.id,
        severity="RED",
        trigger_type="EQUIPMENT_DEFICIT",
        status="RESOLVED",
        triggered_at=now,
        resolved_at=now,
        details={"violations": []},
    )
    db_session.add(alert)
    await db_session.flush()

    window = SpecialStatusWindow(
        project_id=project.id,
        alert_id=alert.id,
        type="PURPLE",
        created_by_user_id=engineer.id,
        start_time=now,
        target_deadline=now + timedelta(days=2),
        reason_comment="Доп. соглашение",
    )
    project.current_special_status = "PURPLE"
    db_session.add(window)
    await db_session.flush()

    base_shift = await client.post(
        f"/api/v1/projects/{project.id}/schedules/cascade-shift",
        json={
            "from_schedule_id": first_id,
            "shift_days": 4,
            "target_timeline": "BASE",
            "reason_comment": "Утверждено доп. соглашение",
            "document_reference": "ДС-42",
            "close_special_status": True,
        },
        headers=eng_headers,
    )
    assert base_shift.status_code == 200
    assert base_shift.json()["shifted_stages_count"] == 2

    after_base = (
        await client.get(f"/api/v1/projects/{project.id}/schedules", headers=eng_headers)
    ).json()
    assert datetime.fromisoformat(after_base[0]["base_end_date"]) == orig_base_end + timedelta(days=4)

    await db_session.refresh(project)
    await db_session.refresh(window)
    assert project.current_special_status == "NONE"
    assert project.current_alert_level == "GREEN"
    assert window.actual_end_time is not None
