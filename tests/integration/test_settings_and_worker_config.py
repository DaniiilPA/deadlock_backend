from datetime import datetime, timedelta, timezone
from pathlib import Path
import uuid

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from app.db.models import (
    Alert,
    Camera,
    CameraFrameAnalysis,
    EquipmentType,
    Project,
    ProjectAssignment,
    ProjectSchedule,
    ProjectType,
    StageEquipmentRequirement,
    SystemSetting,
    WorkerConfig,
)
from app.schemas.monitoring import WorkerRuntimeConfig
from app.services.monitoring_service import MonitoringService
from app.tasks.analytics import run_analytics_once
from tests.conftest import auth_headers_for


async def _seed_project(db_session, admin_id: uuid.UUID, *, status: str = "ACTIVE"):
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
        code=f"s5_{uuid.uuid4().hex[:6]}",
        name="Жилой дом",
        description="Stage 5 test type",
    )
    db_session.add(ptype)
    await db_session.flush()

    project = Project(
        name=f"Stage5 Site {uuid.uuid4().hex[:4]}",
        address="Config Ave 1",
        type_id=ptype.id,
        creator_id=admin_id,
        status=status,
        schedule_status=status,
    )
    db_session.add(project)
    await db_session.flush()

    cam = Camera(
        project_id=project.id,
        stream_url="http://mock_camera:8081/cam/1",
        is_active=True,
    )
    db_session.add(cam)
    await db_session.flush()
    return ptype, project, cam


@pytest.mark.integration
async def test_worker_config_db_persistence_and_validation(client, db_session, make_user):
    admin = await make_user(roles=["admin"])
    engineer = await make_user(roles=["engineer"])
    admin_headers = auth_headers_for(admin)
    eng_headers = auth_headers_for(engineer)

    # GET returns persisted or default config
    initial = await client.get("/api/v1/monitoring/worker-config", headers=admin_headers)
    assert initial.status_code == 200
    assert "capture_interval_sec" in initial.json()

    # Non-admin cannot PUT worker-config
    forbidden = await client.put(
        "/api/v1/monitoring/worker-config",
        json={
            "capture_interval_sec": 5,
            "analytics_interval_sec": 10,
            "window_frames_count": 8,
            "idle_pixel_threshold": 12.5,
            "reid_similarity_threshold": 0.82,
            "frame_retention_minutes": 15,
        },
        headers=eng_headers,
    )
    assert forbidden.status_code == 403

    # Invalid bounds rejected by project validation error handler (400 VALIDATION_ERROR)
    invalid = await client.put(
        "/api/v1/monitoring/worker-config",
        json={
            "capture_interval_sec": 0,
            "analytics_interval_sec": 10,
            "window_frames_count": 8,
            "idle_pixel_threshold": 12.5,
            "reid_similarity_threshold": 1.5,
            "frame_retention_minutes": 15,
        },
        headers=admin_headers,
    )
    assert invalid.status_code == 400
    assert invalid.json()["error"]["code"] == "BAD_REQUEST"

    # Admin PUT persists into PostgreSQL worker_configs singleton row (id=1)
    payload = {
        "capture_interval_sec": 4,
        "analytics_interval_sec": 12,
        "window_frames_count": 12,
        "idle_pixel_threshold": 18.5,
        "reid_similarity_threshold": 0.85,
        "frame_retention_minutes": 20,
        "min_idle_duration_sec": 45,
    }
    updated = await client.put(
        "/api/v1/monitoring/worker-config",
        json=payload,
        headers=admin_headers,
    )
    assert updated.status_code == 200
    assert updated.json() == payload

    # Re-read via API and via MonitoringService directly
    fetched = await client.get("/api/v1/monitoring/worker-config", headers=admin_headers)
    assert fetched.status_code == 200
    assert fetched.json() == payload

    svc_cfg = await MonitoringService(db_session).get_worker_config()
    assert svc_cfg.model_dump() == payload

    # If the singleton row is absent, GET returns defaults and PUT re-inserts id=1 cleanly
    await db_session.execute(delete(WorkerConfig))
    await db_session.flush()
    fallback_cfg = await MonitoringService(db_session).get_worker_config()
    assert fallback_cfg == WorkerRuntimeConfig()

    reinserted = await client.put(
        "/api/v1/monitoring/worker-config",
        json=payload,
        headers=admin_headers,
    )
    assert reinserted.status_code == 200
    assert reinserted.json() == payload


@pytest.mark.integration
async def test_system_settings_global_inheritance_and_project_override(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    engineer = await make_user(roles=["engineer"])
    foreman = await make_user(roles=["foreman"])
    admin_headers = auth_headers_for(admin)
    eng_headers = auth_headers_for(engineer)
    foreman_headers = auth_headers_for(foreman)

    ptype = ProjectType(
        code=f"inh_{uuid.uuid4().hex[:6]}",
        name="Школа",
        description="Inheritance test",
    )
    db_session.add(ptype)
    await db_session.flush()

    # Non-admin cannot modify global settings
    forbidden_global = await client.put(
        "/api/v1/dictionaries/system-settings",
        json={
            "yellow_to_red_timeout_hours": 12,
            "idle_threshold_minutes": 20,
            "frame_retention_days": 10,
        },
        headers=eng_headers,
    )
    assert forbidden_global.status_code == 403

    # Invalid global settings rejected by project validation error handler (400 VALIDATION_ERROR)
    bad = await client.put(
        "/api/v1/dictionaries/system-settings",
        json={
            "yellow_to_red_timeout_hours": 0,
            "idle_threshold_minutes": 0,
            "frame_retention_days": 0,
        },
        headers=admin_headers,
    )
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "BAD_REQUEST"

    # Set global settings (backward-compatible 3-field payload gets default work hours)
    put_global = await client.put(
        "/api/v1/dictionaries/system-settings",
        json={
            "yellow_to_red_timeout_hours": 12,
            "idle_threshold_minutes": 20,
            "frame_retention_days": 10,
        },
        headers=admin_headers,
    )
    assert put_global.status_code == 200
    assert put_global.json() == {
        "yellow_to_red_timeout_hours": 12,
        "idle_threshold_minutes": 20,
        "frame_retention_days": 10,
        "work_day_start_hour": 7,
        "work_day_end_hour": 22,
        "site_timezone": "Europe/Moscow",
    }

    # Newly created project inherits global settings dynamically
    created = await client.post(
        "/api/v1/projects",
        json={"name": "Inheriting Site", "address": "Global St 1", "type_id": str(ptype.id)},
        headers=admin_headers,
    )
    assert created.status_code == 201
    project_id = created.json()["id"]

    proj_settings = await client.get(
        f"/api/v1/projects/{project_id}/settings", headers=admin_headers
    )
    assert proj_settings.status_code == 200
    assert proj_settings.json() == {
        "yellow_to_red_timeout_hours": 12,
        "idle_threshold_minutes": 20,
        "frame_retention_days": 10,
        "work_day_start_hour": 7,
        "work_day_end_hour": 22,
        "site_timezone": "Europe/Moscow",
    }

    # Updating global settings immediately propagates to projects without override
    await client.put(
        "/api/v1/dictionaries/system-settings",
        json={
            "yellow_to_red_timeout_hours": 18,
            "idle_threshold_minutes": 15,
            "frame_retention_days": 5,
            "work_day_start_hour": 8,
            "work_day_end_hour": 20,
            "site_timezone": "Asia/Yekaterinburg",
        },
        headers=admin_headers,
    )
    proj_settings_after = await client.get(
        f"/api/v1/projects/{project_id}/settings", headers=admin_headers
    )
    assert proj_settings_after.json() == {
        "yellow_to_red_timeout_hours": 18,
        "idle_threshold_minutes": 15,
        "frame_retention_days": 5,
        "work_day_start_hour": 8,
        "work_day_end_hour": 20,
        "site_timezone": "Asia/Yekaterinburg",
    }

    # Foreman assigned to project still cannot modify project settings (only engineer/admin)
    db_session.add(
        ProjectAssignment(
            project_id=uuid.UUID(project_id),
            user_id=foreman.id,
            role_in_project="foreman",
        )
    )
    await db_session.flush()
    forbidden_proj = await client.put(
        f"/api/v1/projects/{project_id}/settings",
        json={
            "yellow_to_red_timeout_hours": 6,
            "idle_threshold_minutes": 45,
            "frame_retention_days": 2,
        },
        headers=foreman_headers,
    )
    assert forbidden_proj.status_code == 403

    # Setting 3-field per-project override inherits global work hours/timezone (doesn't clobber to defaults!)
    override = await client.put(
        f"/api/v1/projects/{project_id}/settings",
        json={
            "yellow_to_red_timeout_hours": 6,
            "idle_threshold_minutes": 45,
            "frame_retention_days": 2,
        },
        headers=admin_headers,
    )
    assert override.status_code == 200
    assert override.json() == {
        "yellow_to_red_timeout_hours": 6,
        "idle_threshold_minutes": 45,
        "frame_retention_days": 2,
        "work_day_start_hour": 8,
        "work_day_end_hour": 20,
        "site_timezone": "Asia/Yekaterinburg",
    }

    # Updating global settings with legacy 3-field payload preserves configured work hours/timezone
    global_legacy_put = await client.put(
        "/api/v1/dictionaries/system-settings",
        json={
            "yellow_to_red_timeout_hours": 24,
            "idle_threshold_minutes": 15,
            "frame_retention_days": 5,
        },
        headers=admin_headers,
    )
    assert global_legacy_put.status_code == 200
    assert global_legacy_put.json() == {
        "yellow_to_red_timeout_hours": 24,
        "idle_threshold_minutes": 15,
        "frame_retention_days": 5,
        "work_day_start_hour": 8,
        "work_day_end_hour": 20,
        "site_timezone": "Asia/Yekaterinburg",
    }


@pytest.mark.integration
async def test_analytics_respects_system_settings_timeout_and_idle_lookback(
    db_session, make_user
):
    admin = await make_user(roles=["admin"])
    _ptype, project, cam = await _seed_project(db_session, admin.id)

    # Deterministic daytime timestamp (12:00 UTC == 15:00 Europe/Moscow)
    now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    stage = ProjectSchedule(
        project_id=project.id,
        stage_name="Земляные работы",
        substage_name="Котлован",
        sequence_order=1,
        base_start_date=now - timedelta(days=1),
        base_end_date=now + timedelta(days=5),
        status="IN_PROGRESS",
        is_critical_path=False,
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

    # Per-project SystemSetting: 6h escalation timeout, 10m frame lookback window
    db_session.add(
        SystemSetting(
            project_id=project.id,
            yellow_to_red_timeout_hours=6,
            idle_threshold_minutes=10,
            frame_retention_days=7,
        )
    )
    await db_session.flush()

    monitoring = MonitoringService(db_session)
    cfg = WorkerRuntimeConfig(window_frames_count=10, idle_pixel_threshold=15.0)

    # Two STALE frames (25m and 24m ago, older than idle_threshold_minutes=10) -> must be ignored
    for mins_ago in (25, 24):
        await monitoring.record_frame_analysis(
            camera_id=cam.id,
            project_id=project.id,
            captured_at=now - timedelta(minutes=mins_ago),
            image_path=f"/tmp/stale_{mins_ago}.jpg",
            detections=[{"idx": 0, "class": "excavator", "confidence": 0.9, "bbox": [100, 100, 200, 200]}],
            embeddings=[{"idx": 0, "vector": [1.0, 0.0]}],
            commit=False,
        )
    await db_session.flush()

    skipped = await run_analytics_once(db_session, cfg, now=now)
    assert skipped == 0

    # Two FRESH stationary frames (2m and 1m ago, within 10m lookback) -> triggers YELLOW EQUIPMENT_IDLE
    for mins_ago in (2, 1):
        await monitoring.record_frame_analysis(
            camera_id=cam.id,
            project_id=project.id,
            captured_at=now - timedelta(minutes=mins_ago),
            image_path=f"/tmp/fresh_{mins_ago}.jpg",
            detections=[{"idx": 0, "class": "excavator", "confidence": 0.9, "bbox": [100, 100, 200, 200]}],
            embeddings=[{"idx": 0, "vector": [1.0, 0.0]}],
            commit=False,
        )
    await db_session.flush()

    processed = await run_analytics_once(db_session, cfg, now=now)
    assert processed == 1

    alert = await db_session.scalar(
        select(Alert).where(Alert.project_id == project.id, Alert.status == "OPEN")
    )
    assert alert is not None
    assert alert.severity == "YELLOW"
    assert alert.trigger_type == "EQUIPMENT_IDLE"
    assert alert.escalate_at is not None
    # Must use SystemSetting.yellow_to_red_timeout_hours=6 (NOT hardcoded 24h)
    delta_hours = (alert.escalate_at - alert.triggered_at).total_seconds() / 3600.0
    assert delta_hours == pytest.approx(6.0, abs=0.05)


@pytest.mark.integration
async def test_cleanup_frames_by_policy_applies_worker_minutes_and_per_project_retention_days(
    db_session, make_user, tmp_path: Path
):
    admin = await make_user(roles=["admin"])
    _pt_a, proj_a, cam_a = await _seed_project(db_session, admin.id)
    _pt_b, proj_b, cam_b = await _seed_project(db_session, admin.id)

    # Ensure clean global setting (7 days) and per-project override for B (2 days)
    await db_session.execute(delete(SystemSetting).where(SystemSetting.project_id.is_(None)))
    db_session.add_all(
        [
            SystemSetting(
                project_id=None,
                yellow_to_red_timeout_hours=48,
                idle_threshold_minutes=30,
                frame_retention_days=7,
            ),
            SystemSetting(
                project_id=proj_b.id,
                yellow_to_red_timeout_hours=48,
                idle_threshold_minutes=30,
                frame_retention_days=2,
            ),
        ]
    )

    monitoring = MonitoringService(db_session)
    await monitoring.update_worker_config(WorkerRuntimeConfig(frame_retention_minutes=5))

    # Deterministic daytime timestamp (12:00 UTC == 15:00 Europe/Moscow)
    now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    f_a_transient_old = tmp_path / "a_transient_old.jpg"
    f_a_transient_new = tmp_path / "a_transient_new.jpg"
    f_a_report_4d = tmp_path / "a_report_4d.jpg"
    f_a_report_10d = tmp_path / "a_report_10d.jpg"
    f_b_report_4d = tmp_path / "b_report_4d.jpg"
    for p in (
        f_a_transient_old,
        f_a_transient_new,
        f_a_report_4d,
        f_a_report_10d,
        f_b_report_4d,
    ):
        p.write_bytes(b"img")

    db_session.add_all(
        [
            CameraFrameAnalysis(
                camera_id=cam_a.id,
                project_id=proj_a.id,
                captured_at=now - timedelta(minutes=10),
                image_path=str(f_a_transient_old),
                is_saved_for_report=False,
            ),
            CameraFrameAnalysis(
                camera_id=cam_a.id,
                project_id=proj_a.id,
                captured_at=now - timedelta(minutes=2),
                image_path=str(f_a_transient_new),
                is_saved_for_report=False,
            ),
            CameraFrameAnalysis(
                camera_id=cam_a.id,
                project_id=proj_a.id,
                captured_at=now - timedelta(days=4),
                image_path=str(f_a_report_4d),
                is_saved_for_report=True,
            ),
            CameraFrameAnalysis(
                camera_id=cam_a.id,
                project_id=proj_a.id,
                captured_at=now - timedelta(days=10),
                image_path=str(f_a_report_10d),
                is_saved_for_report=True,
            ),
            CameraFrameAnalysis(
                camera_id=cam_b.id,
                project_id=proj_b.id,
                captured_at=now - timedelta(days=4),
                image_path=str(f_b_report_4d),
                is_saved_for_report=True,
            ),
        ]
    )
    await db_session.flush()

    stats = await monitoring.cleanup_frames_by_policy(now=now)
    assert stats["transient_records_deleted"] == 1
    assert stats["report_records_deleted"] == 2
    assert stats["db_records_deleted"] == 3
    assert stats["files_deleted"] == 3

    assert not f_a_transient_old.exists()
    assert f_a_transient_new.exists()
    assert f_a_report_4d.exists()  # 4d < 7d global retention
    assert not f_a_report_10d.exists()  # 10d > 7d global retention
    assert not f_b_report_4d.exists()  # 4d > 2d project B override


@pytest.mark.integration
async def test_db_constraints_enforced_by_postgresql(db_session, make_user):
    admin = await make_user(roles=["admin"])
    engineer = await make_user(roles=["engineer"])
    _ptype, project, _cam = await _seed_project(db_session, admin.id)

    # 1. UNIQUE(project_id, user_id) on project_assignments
    db_session.add(
        ProjectAssignment(
            project_id=project.id,
            user_id=engineer.id,
            role_in_project="engineer",
        )
    )
    await db_session.flush()

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                ProjectAssignment(
                    project_id=project.id,
                    user_id=engineer.id,
                    role_in_project="engineer",
                )
            )
            await db_session.flush()

    # 2. Partial unique index uq_system_settings_global (at most 1 row WHERE project_id IS NULL)
    await db_session.execute(delete(SystemSetting).where(SystemSetting.project_id.is_(None)))
    db_session.add(SystemSetting(project_id=None))
    await db_session.flush()

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(SystemSetting(project_id=None))
            await db_session.flush()

    # 3. CheckConstraint ck_worker_configs_singleton (id must be 1)
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(WorkerConfig(id=2))
            await db_session.flush()
