from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import select

from app.db.models import (
    Alert,
    Camera,
    EquipmentType,
    Project,
    ProjectAssignment,
    ProjectSchedule,
    ProjectType,
    StageEquipmentRequirement,
    SpecialStatusWindow,
)
from app.schemas import AlertResolveRequest, AlertTriggerRequest
from app.schemas.monitoring import WorkerRuntimeConfig
from app.services.alert_service import AlertService
from app.services.monitoring_service import MonitoringService
from app.tasks.analytics import IdleDurationTracker, run_analytics_once
from tests.conftest import auth_headers_for


async def _seed_site(
    db_session,
    admin_id: uuid.UUID,
    *,
    is_critical_path: bool = True,
    now: datetime,
    cam_active: bool = True,
):
    for code, name in (("excavator", "Экскаватор"), ("bulldozer", "Бульдозер")):
        if not await db_session.scalar(select(EquipmentType).where(EquipmentType.code == code)):
            db_session.add(EquipmentType(code=code, name=name, ml_class_names=[code]))

    ptype = ProjectType(
        code=f"s10_{uuid.uuid4().hex[:6]}",
        name="Школа",
        description="Stage 10 test type",
    )
    db_session.add(ptype)
    await db_session.flush()

    project = Project(
        name=f"Stage10 Site {uuid.uuid4().hex[:4]}",
        address="Pipeline St 10",
        type_id=ptype.id,
        creator_id=admin_id,
        status="ACTIVE",
        schedule_status="ACTIVE",
    )
    db_session.add(project)
    await db_session.flush()

    stage = ProjectSchedule(
        project_id=project.id,
        stage_name="Земляные работы",
        substage_name="Котлован",
        sequence_order=1,
        base_start_date=now - timedelta(days=2),
        base_end_date=now + timedelta(days=5),
        phantom_start_date=now - timedelta(days=2),
        phantom_end_date=now + timedelta(days=5),
        status="IN_PROGRESS",
        is_critical_path=is_critical_path,
        allowed_equipment=["bulldozer"],
    )
    db_session.add(stage)
    await db_session.flush()

    db_session.add(
        StageEquipmentRequirement(
            schedule_id=stage.id,
            equipment_type="excavator",
            required_count=1,
        )
    )
    cam = Camera(
        project_id=project.id,
        stream_url="http://mock_camera:8081/cam/1",
        is_active=cam_active,
    )
    db_session.add(cam)
    await db_session.commit()
    return project, stage, cam


@pytest.mark.integration
async def test_inactive_camera_ignored_and_dead_camera_does_not_fire_false_idle(
    db_session, make_user
):
    admin = await make_user(roles=["admin"])
    day_now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    project, _stage, cam_active = await _seed_site(
        db_session, admin.id, is_critical_path=False, now=day_now, cam_active=True
    )
    cam_inactive = Camera(
        project_id=project.id,
        stream_url="http://mock_camera:8081/cam/disabled",
        is_active=False,
    )
    db_session.add(cam_inactive)
    await db_session.commit()

    monitoring = MonitoringService(db_session)
    tracker = IdleDurationTracker()
    cfg = WorkerRuntimeConfig(window_frames_count=10, min_idle_duration_sec=30)

    # Add 2 fresh frames ONLY to the INACTIVE camera -> must be ignored (processed == 0)
    for sec in (20, 10):
        await monitoring.record_frame_analysis(
            camera_id=cam_inactive.id,
            project_id=project.id,
            captured_at=day_now - timedelta(seconds=sec),
            image_path=f"/tmp/inact_{sec}.jpg",
            detections=[],
            embeddings=[],
            commit=False,
        )
    await db_session.commit()

    assert await run_analytics_once(db_session, cfg, now=day_now, idle_tracker=tracker) == 0

    # Add 2 stationary excavator frames (10s span < 30s min_idle_duration_sec) to ACTIVE camera
    for sec in (20, 10):
        await monitoring.record_frame_analysis(
            camera_id=cam_active.id,
            project_id=project.id,
            captured_at=day_now - timedelta(seconds=sec),
            image_path=f"/tmp/act_{sec}.jpg",
            detections=[{"idx": 0, "class": "excavator", "confidence": 0.9, "bbox": [100, 100, 200, 200]}],
            embeddings=[{"idx": 0, "vector": [1.0, 0.0]}],
            commit=False,
        )
    await db_session.commit()

    assert await run_analytics_once(db_session, cfg, now=day_now, idle_tracker=tracker) == 1
    assert (
        await db_session.scalar(
            select(Alert).where(Alert.project_id == project.id, Alert.status == "OPEN")
        )
        is None
    )

    # Now camera DIES (no new frames arrive), wall clock advances +60s (> 30s threshold):
    # IdleDurationTracker uses frames[-1].captured_at (NOT wall-clock now), so NO false idle alert!
    later = day_now + timedelta(seconds=60)
    assert await run_analytics_once(db_session, cfg, now=later, idle_tracker=tracker) == 1
    assert (
        await db_session.scalar(
            select(Alert).where(Alert.project_id == project.id, Alert.status == "OPEN")
        )
        is None
    )

    # When project transitions to COMPLETED, IdleDurationTracker must evict its keys on next tick
    assert any(pid == project.id for pid, _ in tracker._state)
    project.status = "COMPLETED"
    await db_session.commit()
    await run_analytics_once(db_session, cfg, now=later + timedelta(seconds=6), idle_tracker=tracker)
    assert not any(pid == project.id for pid, _ in tracker._state)


@pytest.mark.integration
async def test_special_status_suppresses_escalation_and_clears_background_alerts_on_close_and_shift(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    engineer = await make_user(roles=["engineer"])
    now = datetime.now(timezone.utc)
    project, stage, _cam = await _seed_site(
        db_session, admin.id, is_critical_path=True, now=now
    )
    db_session.add(
        ProjectAssignment(
            project_id=project.id, user_id=engineer.id, role_in_project="engineer"
        )
    )
    await db_session.commit()

    alert_svc = AlertService(db_session)
    eng_headers = auth_headers_for(engineer)

    # 1. Trigger initial RED critical-path deficit -> verify top-level is_critical_path for UI badge
    initial_alert = await alert_svc.sync_violations(
        project.id,
        [
            AlertTriggerRequest(
                project_id=project.id,
                schedule_id=stage.id,
                severity="RED",
                trigger_type="EQUIPMENT_DEFICIT",
                details={"message": "Нет экскаватора", "is_critical_path": True},
            )
        ],
    )
    assert initial_alert is not None
    assert initial_alert.details["violations"][0]["is_critical_path"] is True

    # 2. Engineer puts project into PURPLE_STATUS
    await alert_svc.resolve_alert(
        initial_alert.id,
        engineer,
        AlertResolveRequest(
            action_taken="PURPLE_STATUS",
            engineer_comment="Оформляем доп. соглашение",
            target_deadline=now + timedelta(hours=24),
        ),
    )
    await db_session.refresh(project)
    assert project.current_special_status == "PURPLE"
    assert project.current_alert_level == "GREEN"

    # 3. Worker keeps recording background violations during PURPLE (including a YELLOW with 0h escalation)
    bg_yellow = await alert_svc.sync_violations(
        project.id,
        [
            AlertTriggerRequest(
                project_id=project.id,
                schedule_id=stage.id,
                severity="YELLOW",
                trigger_type="EQUIPMENT_IDLE",
                escalation_hours=0,
                details={"message": "Фоновый простой в PURPLE"},
            )
        ],
    )
    assert bg_yellow is not None
    assert bg_yellow.details["recorded_during_special_status"] == "PURPLE"

    # Background YELLOW alert MUST NOT escalate to RED while PURPLE is active
    escalated = await alert_svc.check_and_escalate_alerts()
    assert bg_yellow.id not in escalated
    await db_session.refresh(bg_yellow)
    assert bg_yellow.severity == "YELLOW"

    # Even if a background RED violation is recorded during PURPLE, closing via cascade_shift(BASE)
    # resolves the background special-status alert so project stays GREEN (doesn't snap back to RED)
    bg_red = await alert_svc.sync_violations(
        project.id,
        [
            AlertTriggerRequest(
                project_id=project.id,
                schedule_id=stage.id,
                severity="RED",
                trigger_type="EQUIPMENT_DEFICIT",
                details={"message": "Фоновый дефицит в PURPLE", "is_critical_path": True},
            )
        ],
    )
    assert bg_red is not None and bg_red.severity == "RED"

    shift_resp = await client.post(
        f"/api/v1/projects/{project.id}/schedules/cascade-shift",
        json={
            "from_schedule_id": str(stage.id),
            "shift_days": 5,
            "target_timeline": "BASE",
            "reason_comment": "Доп. соглашение подписано",
            "document_reference": "ДС-10",
            "close_special_status": True,
        },
        headers=eng_headers,
    )
    assert shift_resp.status_code == 200

    await db_session.refresh(project)
    await db_session.refresh(bg_red)
    assert project.current_special_status == "NONE"
    assert project.current_alert_level == "GREEN"
    assert bg_red.status == "RESOLVED"

    # 4. Also verify manual POST /special-statuses/windows/{id}/close resolves background RED alert
    red2 = await alert_svc.sync_violations(
        project.id,
        [
            AlertTriggerRequest(
                project_id=project.id,
                schedule_id=stage.id,
                severity="RED",
                trigger_type="EQUIPMENT_DEFICIT",
                details={"message": "Повторный дефицит"},
            )
        ],
    )
    assert red2 is not None
    await alert_svc.resolve_alert(
        red2.id,
        engineer,
        AlertResolveRequest(
            action_taken="ORANGE_STATUS",
            engineer_comment="Штрафной коридор",
            target_deadline=now + timedelta(hours=12),
        ),
    )
    orange_window = await db_session.scalar(
        select(SpecialStatusWindow).where(
            SpecialStatusWindow.project_id == project.id,
            SpecialStatusWindow.actual_end_time.is_(None),
        )
    )
    assert orange_window is not None

    bg_orange = await alert_svc.sync_violations(
        project.id,
        [
            AlertTriggerRequest(
                project_id=project.id,
                schedule_id=stage.id,
                severity="RED",
                trigger_type="EQUIPMENT_DEFICIT",
                details={"message": "Фоновый дефицит в ORANGE"},
            )
        ],
    )
    assert bg_orange is not None
    assert bg_orange.details["recorded_during_special_status"] == "ORANGE"

    close_resp = await client.post(
        f"/api/v1/special-statuses/windows/{orange_window.id}/close",
        json={"close_comment": "План нагнали"},
        headers=eng_headers,
    )
    assert close_resp.status_code == 200
    await db_session.refresh(project)
    await db_session.refresh(bg_orange)
    assert project.current_special_status == "NONE"
    assert project.current_alert_level == "GREEN"
    assert bg_orange.status == "RESOLVED"

    # 5. Also verify scheduler expiration (check_and_expire_special_statuses) resolves background alerts
    red3 = await alert_svc.sync_violations(
        project.id,
        [
            AlertTriggerRequest(
                project_id=project.id,
                schedule_id=stage.id,
                severity="RED",
                trigger_type="EQUIPMENT_DEFICIT",
                details={"message": "Дефицит перед истечением окна"},
            )
        ],
    )
    assert red3 is not None
    await alert_svc.resolve_alert(
        red3.id,
        engineer,
        AlertResolveRequest(
            action_taken="PURPLE_STATUS",
            engineer_comment="Ожидание поставки",
            target_deadline=now + timedelta(hours=2),
        ),
    )
    expiring_window = await db_session.scalar(
        select(SpecialStatusWindow).where(
            SpecialStatusWindow.project_id == project.id,
            SpecialStatusWindow.actual_end_time.is_(None),
        )
    )
    assert expiring_window is not None
    bg_expiring = await alert_svc.sync_violations(
        project.id,
        [
            AlertTriggerRequest(
                project_id=project.id,
                schedule_id=stage.id,
                severity="RED",
                trigger_type="EQUIPMENT_DEFICIT",
                details={"message": "Фоновый дефицит в истекающем PURPLE"},
            )
        ],
    )
    assert bg_expiring is not None
    expiring_window.target_deadline = now - timedelta(minutes=5)
    await db_session.commit()

    from app.services.special_status_service import SpecialStatusService

    special_svc = SpecialStatusService(db_session)
    expired_ids = await special_svc.check_and_expire_special_statuses()
    assert expiring_window.id in expired_ids
    await db_session.refresh(project)
    await db_session.refresh(bg_expiring)
    assert project.current_special_status == "NONE"
    assert project.current_alert_level == "GREEN"
    assert bg_expiring.status == "RESOLVED"


@pytest.mark.integration
async def test_single_frame_cam2_does_not_advance_idle_clock_and_row_number_keeps_both_cams(
    db_session, make_user
):
    from app.db.models import CameraIntervalAnalytics

    admin = await make_user(roles=["admin"])
    day_now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    project, _stage, cam1 = await _seed_site(
        db_session, admin.id, is_critical_path=False, now=day_now, cam_active=True
    )
    cam2 = Camera(
        project_id=project.id,
        stream_url="http://mock_camera:8081/cam/2",
        is_active=True,
    )
    db_session.add(cam2)
    await db_session.commit()

    monitoring = MonitoringService(db_session)
    tracker = IdleDurationTracker()
    cfg = WorkerRuntimeConfig(window_frames_count=5, min_idle_duration_sec=30)

    # 1. cam1 has 2 stationary frames (10s span < 30s), then stops.
    for sec in (20, 10):
        await monitoring.record_frame_analysis(
            camera_id=cam1.id,
            project_id=project.id,
            captured_at=day_now - timedelta(seconds=sec),
            image_path=f"/tmp/rn_c1_{sec}.jpg",
            detections=[{"idx": 0, "class": "excavator", "confidence": 0.9, "bbox": [100, 100, 200, 200]}],
            embeddings=[{"idx": 0, "vector": [1.0, 0.0]}],
            commit=False,
        )
    await db_session.commit()
    assert await run_analytics_once(db_session, cfg, now=day_now, idle_tracker=tracker) == 1

    # 2. 60s later, cam2 sends ONLY 1 frame (not eligible for motion):
    # MUST NOT advance latest_frame_ts or interval_end for stuck cam1 -> NO false EQUIPMENT_IDLE!
    later = day_now + timedelta(seconds=60)
    await monitoring.record_frame_analysis(
        camera_id=cam2.id,
        project_id=project.id,
        captured_at=later,
        image_path="/tmp/rn_c2_single.jpg",
        detections=[],
        embeddings=[],
        commit=False,
    )
    await db_session.commit()
    assert await run_analytics_once(db_session, cfg, now=later, idle_tracker=tracker) == 1
    assert (
        await db_session.scalar(
            select(Alert).where(Alert.project_id == project.id, Alert.status == "OPEN")
        )
        is None
    )

    # 3. ROW_NUMBER() per-camera fairness: cam1 produces 11 newer empty frames (window_frames_count=5 -> old LIMIT 10
    # would completely evict cam2), while cam2 has 2 slightly earlier frames with a moving excavator -> must NOT starve!
    fair_now = later + timedelta(seconds=60)
    await monitoring.record_frame_analysis(
        camera_id=cam2.id,
        project_id=project.id,
        captured_at=fair_now - timedelta(seconds=40),
        image_path="/tmp/fair_c2_1.jpg",
        detections=[{"idx": 0, "class": "excavator", "confidence": 0.9, "bbox": [100, 100, 200, 200]}],
        embeddings=[{"idx": 0, "vector": [0.0, 1.0]}],
        commit=False,
    )
    await monitoring.record_frame_analysis(
        camera_id=cam2.id,
        project_id=project.id,
        captured_at=fair_now - timedelta(seconds=35),
        image_path="/tmp/fair_c2_2.jpg",
        detections=[{"idx": 0, "class": "excavator", "confidence": 0.9, "bbox": [160, 100, 260, 200]}],
        embeddings=[{"idx": 0, "vector": [0.0, 1.0]}],
        commit=False,
    )
    for i in range(11):
        await monitoring.record_frame_analysis(
            camera_id=cam1.id,
            project_id=project.id,
            captured_at=fair_now - timedelta(seconds=33 - i * 3),
            image_path=f"/tmp/fair_c1_{i}.jpg",
            detections=[],
            embeddings=[],
            commit=False,
        )
    await db_session.commit()

    assert await run_analytics_once(db_session, cfg, now=fair_now, idle_tracker=tracker) == 1
    latest_interval = await db_session.scalar(
        select(CameraIntervalAnalytics)
        .where(CameraIntervalAnalytics.project_id == project.id)
        .order_by(CameraIntervalAnalytics.interval_end.desc())
        .limit(1)
    )
    assert latest_interval is not None
    assert latest_interval.equipment_summary["detected_unique"] == {"excavator": 1}
    assert latest_interval.active_equipment_count == 1
    assert latest_interval.compliance_status == "NORMAL"


@pytest.mark.integration
async def test_complete_stage_early_openapi_summary_matches_engineer_role(test_app):
    schema = test_app.openapi()
    op = schema["paths"]["/api/v1/projects/{project_id}/schedules/{schedule_id}/complete-early"]["post"]
    assert "Инженер" in op["summary"]
    assert "Прораб" not in op["summary"]
