from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import select

from app.db.models import (
    Alert,
    AuditTrail,
    Camera,
    CameraIntervalAnalytics,
    Project,
    ProjectAssignment,
    ProjectSchedule,
    ProjectType,
    SpecialStatusWindow,
)
from app.repositories.analytics_repo import AnalyticsRepository
from app.repositories.project_repo import ProjectRegistryRow, ProjectRepository
from app.schemas import (
    AlertDetails,
    AlertResponse,
    CameraSnapshotResponse,
    EquipmentSummary,
    IntervalAnalyticsResponse,
)
from app.services.monitoring_service import MonitoringService
from tests.conftest import auth_headers_for


async def _make_project(
    db_session,
    admin_id: uuid.UUID,
    *,
    alert_level: str = "GREEN",
    special_status: str = "NONE",
    suffix: str = "",
) -> Project:
    ptype = ProjectType(
        code=f"s12_{suffix}_{uuid.uuid4().hex[:6]}",
        name="Жилой дом",
        description="Stage 12 type",
    )
    db_session.add(ptype)
    await db_session.flush()

    project = Project(
        name=f"Stage12 {suffix} {uuid.uuid4().hex[:4]}",
        address="Clean Arch St 12",
        type_id=ptype.id,
        creator_id=admin_id,
        status="ACTIVE",
        schedule_status="ACTIVE",
        current_alert_level=alert_level,
        current_special_status=special_status,
    )
    db_session.add(project)
    await db_session.flush()
    return project


@pytest.mark.integration
async def test_cascade_shift_records_special_status_closed_audit_via_special_status_service(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    engineer = await make_user(roles=["engineer"])
    now = datetime.now(timezone.utc)

    project = await _make_project(
        db_session, admin.id, special_status="PURPLE", suffix="audit"
    )
    db_session.add(
        ProjectAssignment(
            project_id=project.id, user_id=engineer.id, role_in_project="engineer"
        )
    )
    stage = ProjectSchedule(
        project_id=project.id,
        stage_name="Этап 1",
        substage_name="Котлован",
        sequence_order=1,
        base_start_date=now - timedelta(days=1),
        base_end_date=now + timedelta(days=5),
        phantom_start_date=now - timedelta(days=1),
        phantom_end_date=now + timedelta(days=5),
        status="IN_PROGRESS",
    )
    alert = Alert(
        project_id=project.id,
        severity="RED",
        trigger_type="EQUIPMENT_DEFICIT",
        status="RESOLVED",
        triggered_at=now - timedelta(hours=2),
        resolved_at=now - timedelta(hours=1),
        details={"violations": []},
    )
    db_session.add_all([stage, alert])
    await db_session.flush()

    window = SpecialStatusWindow(
        project_id=project.id,
        alert_id=alert.id,
        type="PURPLE",
        created_by_user_id=engineer.id,
        start_time=now - timedelta(hours=1),
        target_deadline=now + timedelta(days=2),
        reason_comment="Оформляем ДС",
    )
    db_session.add(window)
    await db_session.commit()

    resp = await client.post(
        f"/api/v1/projects/{project.id}/schedules/cascade-shift",
        json={
            "from_schedule_id": str(stage.id),
            "shift_days": 3,
            "target_timeline": "BASE",
            "reason_comment": "Подписано ДС",
            "document_reference": "ДС-12",
            "close_special_status": True,
        },
        headers=auth_headers_for(engineer),
    )
    assert resp.status_code == 200

    audits = (
        await db_session.scalars(
            select(AuditTrail).where(AuditTrail.project_id == project.id)
        )
    ).all()
    action_types = {a.action_type for a in audits}
    assert "SPECIAL_STATUS_CLOSED" in action_types
    assert "CASCADE_SHIFT" in action_types


@pytest.mark.integration
async def test_dependencies_return_unified_domain_error_codes_for_403_and_404(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    plain_user = await make_user(roles=["user"])
    foreman = await make_user(roles=["foreman"])
    project = await _make_project(db_session, admin.id, suffix="deps")
    await db_session.commit()

    # 1. Missing global role -> 403 FORBIDDEN (not HTTP_403)
    resp_role = await client.get(
        "/api/v1/auth/users", headers=auth_headers_for(plain_user)
    )
    assert resp_role.status_code == 403
    assert resp_role.json()["error"]["code"] == "FORBIDDEN"

    # 2. Missing project on require_project_access -> 404 PROJECT_NOT_FOUND (not HTTP_404)
    resp_missing = await client.get(
        f"/api/v1/projects/{uuid.uuid4()}/schedules",
        headers=auth_headers_for(foreman),
    )
    assert resp_missing.status_code == 404
    assert resp_missing.json()["error"]["code"] == "PROJECT_NOT_FOUND"

    # 3. Unassigned foreman on require_project_access -> 403 FORBIDDEN
    resp_unassigned = await client.get(
        f"/api/v1/projects/{project.id}/schedules",
        headers=auth_headers_for(foreman),
    )
    assert resp_unassigned.status_code == 403
    assert resp_unassigned.json()["error"]["code"] == "FORBIDDEN"

    # 4. Missing window on require_window_access -> 404 NOT_FOUND
    resp_win = await client.post(
        f"/api/v1/special-statuses/windows/{uuid.uuid4()}/close",
        json={"close_comment": "Закрытие"},
        headers=auth_headers_for(foreman),
    )
    assert resp_win.status_code == 404
    assert resp_win.json()["error"]["code"] == "NOT_FOUND"

    # 5. Existing window accessed by non-engineer (foreman assigned to project) -> 403 FORBIDDEN
    now = datetime.now(timezone.utc)
    db_session.add(
        ProjectAssignment(
            project_id=project.id, user_id=foreman.id, role_in_project="foreman"
        )
    )
    alert = Alert(
        project_id=project.id,
        severity="RED",
        trigger_type="EQUIPMENT_DEFICIT",
        status="RESOLVED",
        triggered_at=now,
        resolved_at=now,
        details={"violations": [{"type": "EQUIPMENT_DEFICIT", "severity": "RED", "message": None}]},
    )
    db_session.add(alert)
    await db_session.flush()
    window = SpecialStatusWindow(
        project_id=project.id,
        alert_id=alert.id,
        type="PURPLE",
        created_by_user_id=admin.id,
        start_time=now,
        target_deadline=now + timedelta(days=1),
        reason_comment="Окно для проверки RBAC",
    )
    db_session.add(window)
    await db_session.commit()

    resp_win_403 = await client.post(
        f"/api/v1/special-statuses/windows/{window.id}/close",
        json={"close_comment": "Попытка прораба"},
        headers=auth_headers_for(foreman),
    )
    assert resp_win_403.status_code == 403
    assert resp_win_403.json()["error"]["code"] == "FORBIDDEN"

    # 6. Legacy alert violation with message=None validates cleanly without 500
    dto = AlertResponse.model_validate(alert)
    assert dto.details is not None
    assert dto.details.violations[0].message == ""


@pytest.mark.integration
async def test_single_query_department_counts_typed_registry_row_snapshots_and_jsonb_schemas(
    db_session, make_user
):
    admin = await make_user(roles=["admin"])
    now = datetime.now(timezone.utc)

    analytics_repo = AnalyticsRepository(db_session)
    before = await analytics_repo.get_department_counts()

    p_green = await _make_project(db_session, admin.id, alert_level="GREEN", suffix="g")
    await _make_project(db_session, admin.id, alert_level="YELLOW", suffix="y")
    await _make_project(db_session, admin.id, alert_level="RED", suffix="r")
    await _make_project(
        db_session, admin.id, alert_level="GREEN", special_status="PURPLE", suffix="p"
    )
    await _make_project(
        db_session, admin.id, alert_level="GREEN", special_status="ORANGE", suffix="o"
    )
    cam = Camera(
        project_id=p_green.id, stream_url="http://mock_camera:8081/cam/1", is_active=True
    )
    interval = CameraIntervalAnalytics(
        project_id=p_green.id,
        interval_start=now - timedelta(seconds=20),
        interval_end=now,
        active_equipment_count=1,
        idle_equipment_count=0,
        required_equipment_count=1,
        equipment_summary={
            "required": {"excavator": 1},
            "allowed": ["dump_truck"],
            "detected_unique": {"excavator": 1},
            "idle_breakdown": {},
        },
        compliance_status="NORMAL",
    )
    alert = Alert(
        project_id=p_green.id,
        severity="RED",
        trigger_type="EQUIPMENT_DEFICIT",
        status="OPEN",
        triggered_at=now,
        details={
            "recorded_during_special_status": "PURPLE",
            "violations": [
                {
                    "type": "EQUIPMENT_DEFICIT",
                    "severity": "RED",
                    "message": "Дефицит",
                    "is_critical_path": True,
                    "details": {"missing_equipment": {"excavator": {"missing": 1}}},
                }
            ],
        },
    )
    db_session.add_all([cam, interval, alert])
    await db_session.commit()

    # 1. Single-query department counts matches exact deltas without double-counting PURPLE/ORANGE
    after = await analytics_repo.get_department_counts()
    assert after["total_projects"] - before["total_projects"] == 5
    assert after["green_count"] - before["green_count"] == 1
    assert after["yellow_count"] - before["yellow_count"] == 1
    assert after["red_count"] - before["red_count"] == 1
    assert after["purple_count"] - before["purple_count"] == 1
    assert after["orange_count"] - before["orange_count"] == 1

    # 2. ProjectRepository.get_projects_registry returns typed ProjectRegistryRow objects
    project_repo = ProjectRepository(db_session)
    rows = await project_repo.get_projects_registry(user_id=admin.id, is_admin=True)
    assert rows and all(isinstance(r, ProjectRegistryRow) for r in rows)

    # 3. MonitoringService.get_project_cameras_snapshots returns list[CameraSnapshotResponse]
    monitoring = MonitoringService(db_session)
    snaps = await monitoring.get_project_cameras_snapshots(p_green.id)
    assert len(snaps) == 1
    assert isinstance(snaps[0], CameraSnapshotResponse)
    assert snaps[0].camera_id == cam.id

    # 4. Typed JSONB schemas validate ORM rows cleanly
    interval_dto = IntervalAnalyticsResponse.model_validate(interval)
    assert isinstance(interval_dto.equipment_summary, EquipmentSummary)
    assert interval_dto.equipment_summary.required == {"excavator": 1}

    alert_dto = AlertResponse.model_validate(alert)
    assert isinstance(alert_dto.details, AlertDetails)
    assert alert_dto.details.recorded_during_special_status == "PURPLE"
    assert len(alert_dto.details.violations) == 1
    assert alert_dto.details.violations[0].is_critical_path is True
