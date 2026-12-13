from datetime import datetime, timedelta, timezone
from pathlib import Path
import uuid

import httpx
import pytest
from sqlalchemy import select

from app.core.config import settings
from app.db.models import (
    Alert,
    Camera,
    CameraFrameAnalysis,
    EquipmentType,
    Project,
    ProjectSchedule,
    ProjectType,
    StageEquipmentRequirement,
    SystemSetting,
)
from app.schemas.monitoring import WorkerRuntimeConfig
from app.services.monitoring_service import MonitoringService
from app.tasks.analytics import IdleDurationTracker, run_analytics_once
from app.tasks.vision import capture_active_projects_once, fetch_camera_frame
from tests.conftest import auth_headers_for


async def _seed_active_site(
    db_session,
    admin_id: uuid.UUID,
    *,
    stage_status: str = "IN_PROGRESS",
    is_critical_path: bool = True,
    now: datetime,
):
    for code, name, ml_names in (
        ("excavator", "Экскаватор", ["excavator"]),
        ("dump_truck", "Самосвал", ["dump_truck"]),
    ):
        existing = await db_session.scalar(
            select(EquipmentType).where(EquipmentType.code == code)
        )
        if not existing:
            db_session.add(
                EquipmentType(code=code, name=name, ml_class_names=ml_names)
            )

    ptype = ProjectType(
        code=f"s7_{uuid.uuid4().hex[:6]}",
        name="Жилой дом",
        description="Stage 7 pipeline test",
    )
    db_session.add(ptype)
    await db_session.flush()

    project = Project(
        name=f"Stage7 Site {uuid.uuid4().hex[:4]}",
        address="Pipeline Ave 7",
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
        base_start_date=now - timedelta(days=1) if stage_status != "PLANNED" else now + timedelta(days=3),
        base_end_date=now + timedelta(days=5),
        status=stage_status,
        is_critical_path=is_critical_path,
        allowed_equipment=["dump_truck"],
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
        is_active=True,
    )
    db_session.add(cam)
    await db_session.flush()
    return project, stage, cam


@pytest.mark.integration
async def test_alert_evidence_frames_marked_saved_and_survive_transient_cleanup(
    db_session, make_user, tmp_path: Path
):
    admin = await make_user(roles=["admin"])
    day_now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    project, _stage, cam = await _seed_active_site(
        db_session, admin.id, is_critical_path=True, now=day_now
    )

    f1_path = tmp_path / "ev1.jpg"
    f2_path = tmp_path / "ev2.jpg"
    f1_path.write_bytes(b"\xff\xd8\xff\xe0ev1")
    f2_path.write_bytes(b"\xff\xd8\xff\xe0ev2")

    monitoring = MonitoringService(db_session)
    await monitoring.update_worker_config(WorkerRuntimeConfig(frame_retention_minutes=5))

    # Two empty frames -> triggers RED EQUIPMENT_DEFICIT with f2 as trigger_frame_id
    frame1 = await monitoring.record_frame_analysis(
        camera_id=cam.id,
        project_id=project.id,
        captured_at=day_now - timedelta(seconds=20),
        image_path=str(f1_path),
        detections=[],
        embeddings=[],
        commit=False,
    )
    frame2 = await monitoring.record_frame_analysis(
        camera_id=cam.id,
        project_id=project.id,
        captured_at=day_now - timedelta(seconds=10),
        image_path=str(f2_path),
        detections=[],
        embeddings=[],
        commit=False,
    )
    await db_session.flush()

    cfg = WorkerRuntimeConfig(window_frames_count=10, min_idle_duration_sec=30)
    processed = await run_analytics_once(
        db_session, cfg, now=day_now, idle_tracker=IdleDurationTracker()
    )
    assert processed == 1

    alert = await db_session.scalar(
        select(Alert).where(Alert.project_id == project.id, Alert.status == "OPEN")
    )
    assert alert is not None
    assert alert.trigger_frame_id == frame2.id

    # frame2 must now be marked is_saved_for_report=True, while frame1 stays False
    await db_session.refresh(frame1)
    await db_session.refresh(frame2)
    assert frame2.is_saved_for_report is True
    assert frame1.is_saved_for_report is False

    # 30 minutes later, transient cleanup deletes frame1 (5m retention), but preserves frame2 (7d retention)
    stats = await monitoring.cleanup_frames_by_policy(now=day_now + timedelta(minutes=30))
    assert stats["transient_records_deleted"] == 1
    assert stats["report_records_deleted"] == 0
    assert not f1_path.exists()
    assert f2_path.exists()

    await db_session.refresh(alert)
    assert alert.trigger_frame_id == frame2.id


@pytest.mark.integration
async def test_resolve_alert_validates_evidence_frame_ownership_and_marks_saved(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    day_now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    proj_a, _stage_a, cam_a = await _seed_active_site(db_session, admin.id, now=day_now)
    proj_b, _stage_b, cam_b = await _seed_active_site(db_session, admin.id, now=day_now)

    frame_a = CameraFrameAnalysis(
        camera_id=cam_a.id,
        project_id=proj_a.id,
        captured_at=day_now,
        image_path="/tmp/a.jpg",
        is_saved_for_report=False,
    )
    frame_b = CameraFrameAnalysis(
        camera_id=cam_b.id,
        project_id=proj_b.id,
        captured_at=day_now,
        image_path="/tmp/b.jpg",
        is_saved_for_report=False,
    )
    alert_a = Alert(
        project_id=proj_a.id,
        severity="RED",
        trigger_type="EQUIPMENT_DEFICIT",
        status="OPEN",
        triggered_at=day_now,
        details={"violations": []},
    )
    db_session.add_all([frame_a, frame_b, alert_a])
    await db_session.flush()

    headers = auth_headers_for(admin)

    # Supplying another project's frame ID must be rejected with 400
    bad = await client.post(
        f"/api/v1/alerts/{alert_a.id}/resolve",
        json={
            "action_taken": "FALSE_ALARM",
            "engineer_comment": "Wrong frame",
            "evidence_frame_ids": [str(frame_b.id)],
        },
        headers=headers,
    )
    assert bad.status_code == 400

    # Supplying project A's own frame succeeds and flips is_saved_for_report -> True
    ok = await client.post(
        f"/api/v1/alerts/{alert_a.id}/resolve",
        json={
            "action_taken": "FALSE_ALARM",
            "engineer_comment": "Confirmed on site",
            "evidence_frame_ids": [str(frame_a.id)],
        },
        headers=headers,
    )
    assert ok.status_code == 200
    await db_session.refresh(frame_a)
    assert frame_a.is_saved_for_report is True


@pytest.mark.integration
async def test_corrupt_http_200_html_from_camera_is_rejected_and_does_not_create_frame(
    db_session, make_user, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings, "STORAGE_DIR", str(tmp_path / "cam_storage"))
    admin = await make_user(roles=["admin"])
    day_now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    project, _stage, _cam = await _seed_active_site(db_session, admin.id, now=day_now)

    html_error_body = b"<html><body><h1>502 Camera NVR Login Required</h1></body></html>"

    def html_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "text/html"}, content=html_error_body)

    def spoofed_ct_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "image/jpeg"}, content=html_error_body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(html_handler)) as http_client:
        saved = await capture_active_projects_once(http_client, db_session)
    assert saved == 0

    target = tmp_path / "spoofed.jpg"
    async with httpx.AsyncClient(transport=httpx.MockTransport(spoofed_ct_handler)) as http_client:
        ok = await fetch_camera_frame(http_client, "http://mock_camera:8081/cam/1", str(target))
    assert ok is False
    assert not target.exists()

    frames = (
        await db_session.scalars(
            select(CameraFrameAnalysis).where(CameraFrameAnalysis.project_id == project.id)
        )
    ).all()
    assert frames == []


@pytest.mark.integration
async def test_night_work_hours_fires_red_work_off_schedule_through_analytics(
    db_session, make_user
):
    admin = await make_user(roles=["admin"])
    # 21:00 UTC == 00:00 Europe/Moscow (night inside 22:00-07:00 restricted hours)
    night_now = datetime.now(timezone.utc).replace(hour=21, minute=0, second=0, microsecond=0)
    project, _stage, cam = await _seed_active_site(db_session, admin.id, now=night_now)

    db_session.add(
        SystemSetting(
            project_id=project.id,
            yellow_to_red_timeout_hours=48,
            idle_threshold_minutes=30,
            frame_retention_days=7,
            work_day_start_hour=7,
            work_day_end_hour=22,
            site_timezone="Europe/Moscow",
        )
    )
    await db_session.flush()

    monitoring = MonitoringService(db_session)
    for step, dx in enumerate((0, 60)):
        await monitoring.record_frame_analysis(
            camera_id=cam.id,
            project_id=project.id,
            captured_at=night_now - timedelta(seconds=20 - step * 10),
            image_path=f"/tmp/night_{step}.jpg",
            detections=[{"idx": 0, "class": "excavator", "confidence": 0.9, "bbox": [100 + dx, 100, 200 + dx, 200]}],
            embeddings=[{"idx": 0, "vector": [1.0, 0.0]}],
            commit=False,
        )
    await db_session.flush()

    cfg = WorkerRuntimeConfig(window_frames_count=10, min_idle_duration_sec=30)
    processed = await run_analytics_once(
        db_session, cfg, now=night_now, idle_tracker=IdleDurationTracker()
    )
    assert processed == 1

    alert = await db_session.scalar(
        select(Alert).where(Alert.project_id == project.id, Alert.status == "OPEN")
    )
    assert alert is not None
    assert alert.severity == "RED"
    assert alert.trigger_type == "WORK_OFF_SCHEDULE"
    assert alert.details["violations"][0]["details"]["reason"] == "NIGHT_HOURS"


@pytest.mark.integration
async def test_flexible_idle_duration_tracks_across_ticks_for_prod_and_demo(
    db_session, make_user
):
    admin = await make_user(roles=["admin"])
    day_now = datetime.now(timezone.utc).replace(hour=10, minute=0, second=0, microsecond=0)
    project, _stage, cam = await _seed_active_site(
        db_session, admin.id, is_critical_path=False, now=day_now
    )
    monitoring = MonitoringService(db_session)
    tracker = IdleDurationTracker()

    # Production config: 180s (3 min) continuous idle required across ticks
    prod_cfg = WorkerRuntimeConfig(
        analytics_interval_sec=60,
        window_frames_count=10,
        min_idle_duration_sec=180,
    )

    async def _add_stationary_pair(tick_ts: datetime) -> None:
        for offset in (20, 10):
            await monitoring.record_frame_analysis(
                camera_id=cam.id,
                project_id=project.id,
                captured_at=tick_ts - timedelta(seconds=offset),
                image_path=f"/tmp/idle_{int(tick_ts.timestamp())}_{offset}.jpg",
                detections=[{"idx": 0, "class": "excavator", "confidence": 0.9, "bbox": [100, 100, 200, 200]}],
                embeddings=[{"idx": 0, "vector": [1.0, 0.0]}],
                commit=False,
            )
        await db_session.flush()

    # Tick 1 at T+0 (window span 10s < 180s) -> NO alert yet
    await _add_stationary_pair(day_now)
    assert await run_analytics_once(db_session, prod_cfg, now=day_now, idle_tracker=tracker) == 1
    assert await db_session.scalar(
        select(Alert).where(Alert.project_id == project.id, Alert.status == "OPEN")
    ) is None

    # Tick 2 at T+100s (elapsed ~120s < 180s) -> still NO alert
    t2 = day_now + timedelta(seconds=100)
    await _add_stationary_pair(t2)
    assert await run_analytics_once(db_session, prod_cfg, now=t2, idle_tracker=tracker) == 1
    assert await db_session.scalar(
        select(Alert).where(Alert.project_id == project.id, Alert.status == "OPEN")
    ) is None

    # Tick 3 at T+180s (elapsed ~200s >= 180s) -> EQUIPMENT_IDLE fires!
    t3 = day_now + timedelta(seconds=180)
    await _add_stationary_pair(t3)
    assert await run_analytics_once(db_session, prod_cfg, now=t3, idle_tracker=tracker) == 1
    alert = await db_session.scalar(
        select(Alert).where(Alert.project_id == project.id, Alert.status == "OPEN")
    )
    assert alert is not None
    assert alert.severity == "YELLOW"
    assert alert.trigger_type == "EQUIPMENT_IDLE"


@pytest.mark.integration
async def test_night_tick_preserves_daytime_yellow_alert_and_escalation_timer(
    db_session, make_user
):
    """Regression: quiet night ticks must NOT auto-resolve daytime YELLOW alerts
    or reset their 48h YELLOW->RED escalation timer."""
    admin = await make_user(roles=["admin"])
    day_now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)  # 15:00 MSK
    project, _stage, cam = await _seed_active_site(
        db_session, admin.id, is_critical_path=False, now=day_now
    )
    db_session.add(
        SystemSetting(
            project_id=project.id,
            yellow_to_red_timeout_hours=48,
            idle_threshold_minutes=30,
            frame_retention_days=7,
            work_day_start_hour=7,
            work_day_end_hour=22,
            site_timezone="Europe/Moscow",
        )
    )
    await db_session.flush()

    monitoring = MonitoringService(db_session)
    cfg = WorkerRuntimeConfig(window_frames_count=10, min_idle_duration_sec=30)
    tracker = IdleDurationTracker()

    # Daytime tick with empty site -> opens YELLOW EQUIPMENT_DEFICIT with 48h escalate_at
    for sec in (20, 10):
        await monitoring.record_frame_analysis(
            camera_id=cam.id,
            project_id=project.id,
            captured_at=day_now - timedelta(seconds=sec),
            image_path=f"/tmp/day_empty_{sec}.jpg",
            detections=[],
            embeddings=[],
            commit=False,
        )
    await db_session.flush()
    assert await run_analytics_once(db_session, cfg, now=day_now, idle_tracker=tracker) == 1

    alert = await db_session.scalar(
        select(Alert).where(Alert.project_id == project.id, Alert.status == "OPEN")
    )
    assert alert is not None
    assert alert.severity == "YELLOW"
    original_escalate_at = alert.escalate_at
    assert original_escalate_at is not None

    # Quiet night tick (20:00 UTC == 23:00 MSK) -> YELLOW alert must remain OPEN with same escalate_at
    night_now = day_now.replace(hour=20, minute=0)
    for sec in (20, 10):
        await monitoring.record_frame_analysis(
            camera_id=cam.id,
            project_id=project.id,
            captured_at=night_now - timedelta(seconds=sec),
            image_path=f"/tmp/night_empty_{sec}.jpg",
            detections=[],
            embeddings=[],
            commit=False,
        )
    await db_session.flush()
    assert await run_analytics_once(db_session, cfg, now=night_now, idle_tracker=tracker) == 1

    await db_session.refresh(alert)
    assert alert.status == "OPEN"
    assert alert.severity == "YELLOW"
    assert alert.escalate_at == original_escalate_at


@pytest.mark.integration
async def test_repeated_ticks_keep_original_evidence_frame_and_do_not_pin_every_frame(
    db_session, make_user
):
    """Regression: subsequent 6s ticks for an already-open violation must keep the
    original trigger_frame_id instead of pinning every single frame as is_saved_for_report=True."""
    admin = await make_user(roles=["admin"])
    day_now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    project, _stage, cam = await _seed_active_site(
        db_session, admin.id, is_critical_path=False, now=day_now
    )
    monitoring = MonitoringService(db_session)
    cfg = WorkerRuntimeConfig(window_frames_count=10, min_idle_duration_sec=30)
    tracker = IdleDurationTracker()

    tick_last_frames: list[CameraFrameAnalysis] = []
    for tick_idx in range(3):
        tick_ts = day_now + timedelta(seconds=tick_idx * 15)
        await monitoring.record_frame_analysis(
            camera_id=cam.id,
            project_id=project.id,
            captured_at=tick_ts - timedelta(seconds=5),
            image_path=f"/tmp/pin_a_{tick_idx}.jpg",
            detections=[],
            embeddings=[],
            commit=False,
        )
        f_last = await monitoring.record_frame_analysis(
            camera_id=cam.id,
            project_id=project.id,
            captured_at=tick_ts,
            image_path=f"/tmp/pin_b_{tick_idx}.jpg",
            detections=[],
            embeddings=[],
            commit=False,
        )
        await db_session.flush()
        tick_last_frames.append(f_last)
        assert await run_analytics_once(db_session, cfg, now=tick_ts, idle_tracker=tracker) == 1

    alert = await db_session.scalar(
        select(Alert).where(Alert.project_id == project.id, Alert.status == "OPEN")
    )
    assert alert is not None
    assert alert.trigger_frame_id == tick_last_frames[0].id

    for f in tick_last_frames:
        await db_session.refresh(f)
    assert tick_last_frames[0].is_saved_for_report is True
    assert tick_last_frames[1].is_saved_for_report is False
    assert tick_last_frames[2].is_saved_for_report is False


@pytest.mark.integration
async def test_multicam_idle_tracker_uses_offending_camera_window_start_not_stale_other_camera(
    db_session, make_user
):
    """Regression: a stale frame from offline cam2 must not backdate idle start for cam1."""
    admin = await make_user(roles=["admin"])
    day_now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    project, _stage, cam1 = await _seed_active_site(
        db_session, admin.id, is_critical_path=False, now=day_now
    )
    cam2 = Camera(
        project_id=project.id,
        stream_url="http://mock_camera:8081/cam/2",
        is_active=True,
    )
    db_session.add(cam2)
    await db_session.flush()

    monitoring = MonitoringService(db_session)
    tracker = IdleDurationTracker()
    cfg = WorkerRuntimeConfig(window_frames_count=10, min_idle_duration_sec=900)

    # cam2 went offline 20 minutes ago (within 30m lookback -> becomes global frames[0])
    await monitoring.record_frame_analysis(
        camera_id=cam2.id,
        project_id=project.id,
        captured_at=day_now - timedelta(minutes=20),
        image_path="/tmp/cam2_stale.jpg",
        detections=[],
        embeddings=[],
        commit=False,
    )
    # cam1 sees stationary excavator only for the last 10 seconds
    for sec in (10, 5):
        await monitoring.record_frame_analysis(
            camera_id=cam1.id,
            project_id=project.id,
            captured_at=day_now - timedelta(seconds=sec),
            image_path=f"/tmp/cam1_t1_{sec}.jpg",
            detections=[{"idx": 0, "class": "excavator", "confidence": 0.9, "bbox": [100, 100, 200, 200]}],
            embeddings=[{"idx": 0, "vector": [1.0, 0.0]}],
            commit=False,
        )
    await db_session.flush()
    assert await run_analytics_once(db_session, cfg, now=day_now, idle_tracker=tracker) == 1

    # Tick 2 at T+6s: cam1 has only been idle ~16s (< 900s) -> must NOT fire EQUIPMENT_IDLE!
    t2 = day_now + timedelta(seconds=6)
    await monitoring.record_frame_analysis(
        camera_id=cam1.id,
        project_id=project.id,
        captured_at=t2,
        image_path="/tmp/cam1_t2.jpg",
        detections=[{"idx": 0, "class": "excavator", "confidence": 0.9, "bbox": [100, 100, 200, 200]}],
        embeddings=[{"idx": 0, "vector": [1.0, 0.0]}],
        commit=False,
    )
    await db_session.flush()
    assert await run_analytics_once(db_session, cfg, now=t2, idle_tracker=tracker) == 1

    alert = await db_session.scalar(
        select(Alert).where(Alert.project_id == project.id, Alert.status == "OPEN")
    )
    assert alert is None

