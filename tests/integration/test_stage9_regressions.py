from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch
import uuid

import pytest
from sqlalchemy import select

from app.db.models import (
    Alert,
    AlertResolution,
    Camera,
    CameraFrameAnalysis,
    CameraIntervalAnalytics,
    EquipmentType,
    Project,
    ProjectAssignment,
    ProjectSchedule,
    ProjectType,
    SystemSetting,
)
from app.repositories.alert_repo import AlertRepository
from app.repositories.schedule_repo import ScheduleRepository
from app.schemas import AlertResolveRequest, AlertTriggerRequest
from app.schemas.monitoring import WorkerRuntimeConfig
from app.services.alert_service import AlertService
from app.services.monitoring_service import MonitoringService
from app.services.schedule_service import ScheduleService
from tests.conftest import auth_headers_for


async def _seed_project(
    db_session,
    admin_id: uuid.UUID,
    *,
    status: str = "ACTIVE",
    schedule_status: str = "ACTIVE",
    suffix: str = "",
) -> Project:
    existing_eq = await db_session.scalar(
        select(EquipmentType).where(EquipmentType.code == "excavator")
    )
    if not existing_eq:
        db_session.add(
            EquipmentType(
                code="excavator",
                name="Экскаватор",
                ml_class_names=["excavator"],
            )
        )

    ptype = ProjectType(
        code=f"s9_{suffix}_{uuid.uuid4().hex[:6]}",
        name="Жилой дом",
        description="Stage 9 regression type",
    )
    db_session.add(ptype)
    await db_session.flush()

    project = Project(
        name=f"Stage9 Site {suffix} {uuid.uuid4().hex[:4]}",
        address="Reliability St 9",
        type_id=ptype.id,
        creator_id=admin_id,
        status=status,
        schedule_status=schedule_status,
    )
    db_session.add(project)
    await db_session.flush()
    return project


@pytest.mark.integration
async def test_delete_camera_removes_files_uses_passive_deletes_and_prevents_dangling_fk_loop(
    client, db_session, make_user, tmp_path: Path
):
    # Verify ORM passive_deletes configuration (avoids loading all frames into RAM on delete)
    assert Camera.frame_analyses.property.passive_deletes is True
    assert Camera.interval_analytics.property.passive_deletes is True

    admin = await make_user(roles=["admin"])
    engineer = await make_user(roles=["engineer"])
    project = await _seed_project(db_session, admin.id, suffix="camdel")
    db_session.add(
        ProjectAssignment(
            project_id=project.id, user_id=engineer.id, role_in_project="engineer"
        )
    )

    now = datetime.now(timezone.utc)
    cam1 = Camera(project_id=project.id, stream_url="http://mock_camera:8081/cam/1")
    cam2 = Camera(project_id=project.id, stream_url="http://mock_camera:8081/cam/2")
    db_session.add_all([cam1, cam2])
    await db_session.flush()

    cam1_file = tmp_path / "cam1_evidence.jpg"
    cam2_file = tmp_path / "cam2_evidence.jpg"
    cam1_file.write_bytes(b"\xff\xd8\xff\xe0cam1")
    cam2_file.write_bytes(b"\xff\xd8\xff\xe0cam2")

    monitoring = MonitoringService(db_session)
    frame_cam1 = await monitoring.record_frame_analysis(
        camera_id=cam1.id,
        project_id=project.id,
        captured_at=now - timedelta(seconds=20),
        image_path=str(cam1_file),
        detections=[],
        embeddings=[],
        commit=False,
    )
    frame_cam2 = await monitoring.record_frame_analysis(
        camera_id=cam2.id,
        project_id=project.id,
        captured_at=now - timedelta(seconds=10),
        image_path=str(cam2_file),
        detections=[],
        embeddings=[],
        commit=False,
    )
    interval = CameraIntervalAnalytics(
        project_id=project.id,
        camera_id=cam1.id,
        interval_start=now - timedelta(seconds=20),
        interval_end=now - timedelta(seconds=10),
        active_equipment_count=0,
        idle_equipment_count=0,
        required_equipment_count=1,
        equipment_summary={},
        compliance_status="VIOLATION",
    )
    db_session.add(interval)
    await db_session.commit()

    # Open a RED alert pinned to frame_cam1
    alert_svc = AlertService(db_session)
    alert = await alert_svc.sync_violations(
        project.id,
        [
            AlertTriggerRequest(
                project_id=project.id,
                severity="RED",
                trigger_type="EQUIPMENT_DEFICIT",
                trigger_frame_id=frame_cam1.id,
                details={"message": "Нет экскаватора"},
            )
        ],
    )
    assert alert is not None
    assert alert.trigger_frame_id == frame_cam1.id

    # Delete cam1 via API -> cascades frame_cam1, nulls interval.camera_id and alert.trigger_frame_id,
    # and removes cam1's JPEG file from disk while leaving cam2's JPEG untouched.
    resp = await client.delete(
        f"/api/v1/cameras/{cam1.id}", headers=auth_headers_for(admin)
    )
    assert resp.status_code == 200
    assert not cam1_file.exists()
    assert cam2_file.exists()

    await db_session.refresh(interval)
    assert interval.camera_id is None
    assert (
        await db_session.scalar(
            select(CameraFrameAnalysis).where(CameraFrameAnalysis.id == frame_cam1.id)
        )
        is None
    )

    # Tick 1 (no new violations, RED kept): MUST NOT crash with ForeignKeyViolationError
    kept = await alert_svc.sync_violations(project.id, [])
    assert kept is not None
    assert kept.trigger_frame_id is None
    assert kept.details["violations"][0]["frame_id"] is None

    # Inject a dead frame_id again to verify fallback to fresh frame_cam2 on merge
    kept.details["violations"][0]["frame_id"] = str(frame_cam1.id)
    from sqlalchemy.orm.attributes import flag_modified

    flag_modified(kept, "details")
    await db_session.commit()

    # Tick 2 (same violation seen with fresh frame_cam2): replaces dead frame_id with frame_cam2
    merged = await alert_svc.sync_violations(
        project.id,
        [
            AlertTriggerRequest(
                project_id=project.id,
                severity="RED",
                trigger_type="EQUIPMENT_DEFICIT",
                trigger_frame_id=frame_cam2.id,
                details={"message": "Нет экскаватора"},
            )
        ],
    )
    assert merged is not None
    assert merged.trigger_frame_id == frame_cam2.id
    assert merged.details["violations"][0]["frame_id"] == str(frame_cam2.id)
    await db_session.refresh(frame_cam2)
    assert frame_cam2.is_saved_for_report is True

    # Inject a second dead frame_id in alert details before resolve_alert ->
    # resolve_alert must keep only existing frame_ids (and still reject bogus user-provided UUIDs).
    merged.details["violations"].append(
        {
            "type": "EQUIPMENT_IDLE",
            "severity": "YELLOW",
            "message": "Простой",
            "schedule_id": None,
            "frame_id": str(frame_cam1.id),
            "created_at": now.isoformat(),
            "escalate_at": None,
            "yellow_escalated_at": None,
            "details": {},
        }
    )
    flag_modified(merged, "details")
    await db_session.commit()

    resolved = await alert_svc.resolve_alert(
        merged.id,
        engineer,
        AlertResolveRequest(
            action_taken="FALSE_ALARM",
            engineer_comment="Проверено после удаления камеры",
        ),
    )
    assert resolved.status == "RESOLVED"
    resolution = await db_session.scalar(
        select(AlertResolution).where(AlertResolution.alert_id == merged.id)
    )
    assert resolution is not None
    assert resolution.evidence_frame_ids == [frame_cam2.id]


@pytest.mark.integration
async def test_escalation_sanitizes_dangling_frame_id_and_skips_non_active_projects(
    db_session, make_user
):
    admin = await make_user(roles=["admin"])
    active_proj = await _seed_project(db_session, admin.id, status="ACTIVE", suffix="esc_a")
    completed_proj = await _seed_project(
        db_session, admin.id, status="COMPLETED", suffix="esc_c"
    )
    now = datetime.now(timezone.utc)
    past = now - timedelta(hours=2)
    dead_frame_id = uuid.uuid4()

    active_alert = Alert(
        project_id=active_proj.id,
        severity="YELLOW",
        trigger_type="EQUIPMENT_IDLE",
        status="OPEN",
        triggered_at=past - timedelta(hours=1),
        escalate_at=past,
        trigger_frame_id=None,
        details={
            "violations": [
                {
                    "type": "EQUIPMENT_IDLE",
                    "severity": "YELLOW",
                    "message": "Простой",
                    "schedule_id": None,
                    "frame_id": str(dead_frame_id),
                    "created_at": (past - timedelta(hours=1)).isoformat(),
                    "escalate_at": past.isoformat(),
                    "yellow_escalated_at": None,
                    "details": {},
                }
            ]
        },
    )
    completed_alert = Alert(
        project_id=completed_proj.id,
        severity="YELLOW",
        trigger_type="EQUIPMENT_IDLE",
        status="OPEN",
        triggered_at=past - timedelta(hours=1),
        escalate_at=past,
        trigger_frame_id=None,
        details={
            "violations": [
                {
                    "type": "EQUIPMENT_IDLE",
                    "severity": "YELLOW",
                    "message": "Простой на завершенном ОКС",
                    "schedule_id": None,
                    "frame_id": None,
                    "created_at": (past - timedelta(hours=1)).isoformat(),
                    "escalate_at": past.isoformat(),
                    "yellow_escalated_at": None,
                    "details": {},
                }
            ]
        },
    )
    db_session.add_all([active_alert, completed_alert])
    await db_session.commit()

    repo = AlertRepository(db_session)
    ready_ids = {a.id for a in await repo.get_alerts_ready_to_escalate(now)}
    assert active_alert.id in ready_ids
    assert completed_alert.id not in ready_ids

    alert_svc = AlertService(db_session)
    escalated_ids = await alert_svc.check_and_escalate_alerts()
    assert active_alert.id in escalated_ids
    assert completed_alert.id not in escalated_ids

    await db_session.refresh(active_alert)
    await db_session.refresh(completed_alert)
    assert active_alert.severity == "RED"
    assert active_alert.trigger_frame_id is None
    assert active_alert.details["violations"][0]["frame_id"] is None
    assert completed_alert.severity == "YELLOW"


@pytest.mark.integration
async def test_delete_expired_report_frames_preserves_frames_referenced_by_open_alerts(
    db_session, make_user, tmp_path: Path
):
    admin = await make_user(roles=["admin"])
    project = await _seed_project(db_session, admin.id, suffix="ret")
    cam = Camera(project_id=project.id, stream_url="http://mock_camera:8081/cam/1")
    db_session.add(cam)
    db_session.add(
        SystemSetting(
            project_id=project.id,
            yellow_to_red_timeout_hours=24,
            idle_threshold_minutes=30,
            frame_retention_days=7,
        )
    )
    await db_session.flush()

    now = datetime.now(timezone.utc)
    old_ts = now - timedelta(days=30)

    open_path = tmp_path / "open_alert_frame.jpg"
    secondary_open_path = tmp_path / "secondary_open_alert_frame.jpg"
    resolved_path = tmp_path / "resolved_alert_frame.jpg"
    open_path.write_bytes(b"\xff\xd8\xff\xe0open")
    secondary_open_path.write_bytes(b"\xff\xd8\xff\xe0sec")
    resolved_path.write_bytes(b"\xff\xd8\xff\xe0res")

    open_frame = CameraFrameAnalysis(
        camera_id=cam.id,
        project_id=project.id,
        captured_at=old_ts,
        processed_at=old_ts,
        image_path=str(open_path),
        is_saved_for_report=True,
        detection_result=[],
        embeddings_data=[],
    )
    secondary_open_frame = CameraFrameAnalysis(
        camera_id=cam.id,
        project_id=project.id,
        captured_at=old_ts,
        processed_at=old_ts,
        image_path=str(secondary_open_path),
        is_saved_for_report=True,
        detection_result=[],
        embeddings_data=[],
    )
    resolved_frame = CameraFrameAnalysis(
        camera_id=cam.id,
        project_id=project.id,
        captured_at=old_ts,
        processed_at=old_ts,
        image_path=str(resolved_path),
        is_saved_for_report=True,
        detection_result=[],
        embeddings_data=[],
    )
    db_session.add_all([open_frame, secondary_open_frame, resolved_frame])
    await db_session.flush()

    open_alert = Alert(
        project_id=project.id,
        severity="RED",
        trigger_type="EQUIPMENT_DEFICIT",
        status="OPEN",
        triggered_at=old_ts,
        trigger_frame_id=open_frame.id,
        details={
            "violations": [
                {"type": "EQUIPMENT_DEFICIT", "frame_id": str(open_frame.id)},
                {"type": "EQUIPMENT_IDLE", "frame_id": str(secondary_open_frame.id)},
            ]
        },
    )
    resolved_alert = Alert(
        project_id=project.id,
        severity="RED",
        trigger_type="EQUIPMENT_DEFICIT",
        status="RESOLVED",
        triggered_at=old_ts,
        resolved_at=old_ts + timedelta(hours=1),
        trigger_frame_id=resolved_frame.id,
        details={"violations": []},
    )
    db_session.add_all([open_alert, resolved_alert])
    await db_session.commit()

    monitoring = MonitoringService(db_session)
    await monitoring.update_worker_config(WorkerRuntimeConfig(frame_retention_minutes=5))
    stats = await monitoring.cleanup_frames_by_policy(now=now)
    assert stats["report_records_deleted"] == 1

    # Primary and secondary frames attached to OPEN alert must survive both in DB and on disk
    assert await db_session.get(CameraFrameAnalysis, open_frame.id) is not None
    assert open_path.exists()
    assert await db_session.get(CameraFrameAnalysis, secondary_open_frame.id) is not None
    assert secondary_open_path.exists()
    # Expired frame from RESOLVED alert must be cleaned up
    assert await db_session.get(CameraFrameAnalysis, resolved_frame.id) is None
    assert not resolved_path.exists()


@pytest.mark.integration
async def test_sync_stage_statuses_blocks_auto_start_over_delayed_and_avoids_lock_on_noop(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    foreman = await make_user(roles=["foreman"])
    project = await _seed_project(db_session, admin.id, suffix="seq")
    other_project = await _seed_project(db_session, admin.id, suffix="seq2")
    db_session.add(
        ProjectAssignment(
            project_id=project.id, user_id=foreman.id, role_in_project="foreman"
        )
    )

    now = datetime.now(timezone.utc)
    stage1 = ProjectSchedule(
        project_id=project.id,
        stage_name="Этап 1",
        substage_name="Котлован",
        sequence_order=1,
        base_start_date=now - timedelta(days=10),
        base_end_date=now - timedelta(days=5),
        phantom_start_date=now - timedelta(days=10),
        phantom_end_date=now - timedelta(days=5),
        status="DELAYED",
        actual_start_date=now - timedelta(days=10),
        is_critical_path=True,
    )
    stage2 = ProjectSchedule(
        project_id=project.id,
        stage_name="Этап 2",
        substage_name="Фундамент",
        sequence_order=2,
        base_start_date=now - timedelta(days=5),
        base_end_date=now + timedelta(days=5),
        phantom_start_date=now - timedelta(days=5),
        phantom_end_date=now + timedelta(days=5),
        status="PLANNED",
        is_critical_path=True,
    )
    db_session.add_all([stage1, stage2])
    await db_session.commit()

    # Deterministic ordering of active project IDs prevents AB-BA deadlocks across workers
    from app.repositories.project_repo import ProjectRepository

    sched_repo = ScheduleRepository(db_session)
    active_ids = await ProjectRepository(db_session).get_active_project_ids()
    assert active_ids == sorted(active_ids)
    assert project.id in active_ids and other_project.id in active_ids

    # On no-op tick (stage1 already DELAYED, stage2 blocked from auto-starting):
    # 1) lock_project_status (FOR UPDATE) MUST NOT even be called (no lock leak!)
    # 2) stage2 MUST stay PLANNED (not auto-started into IN_PROGRESS over DELAYED stage1)
    sched_svc = ScheduleService(db_session, schedule_repo=sched_repo)
    with patch.object(
        sched_repo, "lock_project_status", wraps=sched_repo.lock_project_status
    ) as lock_spy:
        synced = await sched_svc.sync_stage_statuses(project.id, now=now)
        assert lock_spy.await_count == 0

    by_order = {s.sequence_order: s for s in synced}
    assert by_order[1].status == "DELAYED"
    assert by_order[2].status == "PLANNED"

    # Foreman can now manually start Stage 2 without hitting 400 "Этап уже находится в работе"
    start_resp = await client.post(
        f"/api/v1/projects/{project.id}/schedules/{stage2.id}/start",
        headers=auth_headers_for(foreman),
    )
    assert start_resp.status_code == 200
    assert start_resp.json()["status"] == "IN_PROGRESS"

    await db_session.refresh(stage1)
    assert stage1.status == "COMPLETED"

    # Positive check: when Stage 1 is COMPLETED and Stage 2 is PLANNED with base_start <= now,
    # sync_stage_statuses DOES acquire lock, transitions Stage 2 to IN_PROGRESS, and commits!
    stage2.status = "PLANNED"
    stage2.actual_start_date = None
    await db_session.commit()

    with patch.object(
        sched_repo, "lock_project_status", wraps=sched_repo.lock_project_status
    ) as lock_spy:
        synced2 = await sched_svc.sync_stage_statuses(project.id, now=now)
        assert lock_spy.await_count == 1
    assert {s.sequence_order: s.status for s in synced2}[2] == "IN_PROGRESS"

    # Race check: if project became non-ACTIVE between fast-path and FOR UPDATE, rollback & return []
    stage2.status = "PLANNED"
    stage2.actual_start_date = None
    await db_session.commit()

    with (
        patch.object(
            sched_repo,
            "lock_project_status",
            new=AsyncMock(return_value=("COMPLETED", "ACTIVE")),
        ),
        patch.object(
            db_session, "rollback", wraps=db_session.rollback
        ) as rollback_spy,
    ):
        raced = await sched_svc.sync_stage_statuses(project.id, now=now)
        assert raced == []
        assert rollback_spy.await_count == 1


@pytest.mark.integration
async def test_complete_stage_early_resolves_yellow_alert_but_keeps_red_alert_on_project_completion(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    engineer = await make_user(roles=["engineer"])
    now = datetime.now(timezone.utc)

    # Case 1: Project with OPEN YELLOW alert -> completing last stage resolves YELLOW & resets level to GREEN
    proj_y = await _seed_project(db_session, admin.id, suffix="comp_y")
    proj_y.current_alert_level = "YELLOW"
    proj_y.yellow_alert_started_at = now - timedelta(hours=3)
    db_session.add(
        ProjectAssignment(
            project_id=proj_y.id, user_id=engineer.id, role_in_project="engineer"
        )
    )
    stage_y = ProjectSchedule(
        project_id=proj_y.id,
        stage_name="Финал",
        substage_name="Сдача",
        sequence_order=1,
        base_start_date=now - timedelta(days=2),
        base_end_date=now + timedelta(days=2),
        status="IN_PROGRESS",
        is_critical_path=True,
    )
    alert_y = Alert(
        project_id=proj_y.id,
        severity="YELLOW",
        trigger_type="EQUIPMENT_IDLE",
        status="OPEN",
        triggered_at=now - timedelta(hours=3),
        escalate_at=now + timedelta(hours=21),
        details={"violations": []},
    )
    db_session.add_all([stage_y, alert_y])

    # Case 2: Project with OPEN RED alert -> completing last stage preserves OPEN RED for engineer review
    proj_r = await _seed_project(db_session, admin.id, suffix="comp_r")
    proj_r.current_alert_level = "RED"
    db_session.add(
        ProjectAssignment(
            project_id=proj_r.id, user_id=engineer.id, role_in_project="engineer"
        )
    )
    stage_r = ProjectSchedule(
        project_id=proj_r.id,
        stage_name="Финал",
        substage_name="Сдача",
        sequence_order=1,
        base_start_date=now - timedelta(days=2),
        base_end_date=now + timedelta(days=2),
        status="IN_PROGRESS",
        is_critical_path=True,
    )
    alert_r = Alert(
        project_id=proj_r.id,
        severity="RED",
        trigger_type="EQUIPMENT_DEFICIT",
        status="OPEN",
        triggered_at=now - timedelta(hours=2),
        details={"violations": []},
    )
    db_session.add_all([stage_r, alert_r])
    await db_session.commit()

    headers = auth_headers_for(engineer)
    resp_y = await client.post(
        f"/api/v1/projects/{proj_y.id}/schedules/{stage_y.id}/complete-early",
        json={"actual_end_date": now.isoformat(), "foreman_comment": "Объект сдан"},
        headers=headers,
    )
    assert resp_y.status_code == 200
    await db_session.refresh(proj_y)
    await db_session.refresh(alert_y)
    assert proj_y.status == "COMPLETED"
    assert proj_y.current_alert_level == "GREEN"
    assert proj_y.yellow_alert_started_at is None
    assert alert_y.status == "RESOLVED"
    assert alert_y.resolved_at is not None

    resp_r = await client.post(
        f"/api/v1/projects/{proj_r.id}/schedules/{stage_r.id}/complete-early",
        json={"actual_end_date": now.isoformat(), "foreman_comment": "Объект сдан"},
        headers=headers,
    )
    assert resp_r.status_code == 200
    await db_session.refresh(proj_r)
    await db_session.refresh(alert_r)
    assert proj_r.status == "COMPLETED"
    assert proj_r.current_alert_level == "RED"
    assert alert_r.status == "OPEN"
