from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
import uuid

import httpx
from PIL import Image
import pytest
from sqlalchemy import select

from app.core.config import settings
from app.schemas.monitoring import WorkerRuntimeConfig
from app.db.models import (
    Camera,
    CameraFrameAnalysis,
    CameraIntervalAnalytics,
    EquipmentType,
    Project,
    ProjectSchedule,
    ProjectType,
    StageEquipmentRequirement,
)
from app.services.monitoring_service import MonitoringService
from app.tasks.analytics import run_analytics_once
from app.tasks.vision import capture_active_projects_once
from tests.conftest import auth_headers_for


def _make_jpeg_bytes(color: tuple[int, int, int] = (80, 140, 200)) -> bytes:
    img = Image.new("RGB", (320, 240), color=color)
    buf = BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


async def _seed_active_project_with_two_cameras(db_session, admin_id: uuid.UUID):
    for code, name, ml_names in (
        ("excavator", "Экскаватор", ["excavator", "digger"]),
        ("dump_truck", "Самосвал", ["dump_truck"]),
        ("truck", "Грузовик / длинномер", ["truck", "flatbed_truck"]),
    ):
        existing = await db_session.scalar(
            select(EquipmentType).where(EquipmentType.code == code)
        )
        if not existing:
            db_session.add(
                EquipmentType(code=code, name=name, ml_class_names=ml_names)
            )

    ptype = ProjectType(
        code=f"mon_{uuid.uuid4().hex[:6]}",
        name="Жилой дом",
        description="Monitoring integration test",
    )
    db_session.add(ptype)
    await db_session.flush()

    project = Project(
        name="Multi-Cam Site",
        address="Builders Rd 5",
        type_id=ptype.id,
        creator_id=admin_id,
        status="ACTIVE",
        schedule_status="ACTIVE",
    )
    db_session.add(project)
    await db_session.flush()

    now = datetime.now(timezone.utc)
    stage = ProjectSchedule(
        project_id=project.id,
        stage_name="Земляные работы",
        substage_name="Котлован",
        sequence_order=1,
        base_start_date=now - timedelta(days=2),
        base_end_date=now + timedelta(days=5),
        status="IN_PROGRESS",
        is_critical_path=True,
        allowed_equipment=["truck", "dump_truck"],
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

    cam1 = Camera(
        project_id=project.id,
        stream_url="http://mock_camera:8081/cam/1",
        is_active=True,
    )
    cam2 = Camera(
        project_id=project.id,
        stream_url="http://mock_camera:8081/cam/2",
        is_active=True,
    )
    db_session.add_all([cam1, cam2])
    await db_session.flush()
    return project, stage, cam1, cam2


@pytest.mark.integration
async def test_multi_camera_analytics_and_live_summary_do_not_multiply_equipment(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    project, stage, cam1, cam2 = await _seed_active_project_with_two_cameras(
        db_session, admin.id
    )

    # Deterministic daytime timestamp (12:00 UTC == 15:00 Europe/Moscow)
    now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    shared_vec = [0.9, 0.4, 0.1]
    monitoring = MonitoringService(db_session)

    # 2 cameras seeing the SAME moving excavator ("digger" alias -> "excavator") across 2 timestamps
    for step, dx in enumerate((0, 45)):
        ts = now - timedelta(seconds=20 - step * 10)
        for cam in (cam1, cam2):
            await monitoring.record_frame_analysis(
                camera_id=cam.id,
                project_id=project.id,
                captured_at=ts,
                image_path=f"/tmp/cam_{cam.id}_{step}.jpg",
                detections=[
                    {
                        "idx": 0,
                        "class": "digger",
                        "confidence": 0.91,
                        "bbox": [100 + dx, 100, 200 + dx, 200],
                    }
                ],
                embeddings=[{"idx": 0, "vector": shared_vec}],
                commit=False,
            )
    await db_session.flush()

    cfg = WorkerRuntimeConfig(
        window_frames_count=10,
        idle_pixel_threshold=15.0,
        reid_similarity_threshold=0.78,
    )
    processed = await run_analytics_once(db_session, cfg, now=now)
    assert processed >= 1

    # Verify project-level interval record was saved with camera_id=None and count=1 (NOT 2!)
    intervals = (
        await db_session.scalars(
            select(CameraIntervalAnalytics).where(
                CameraIntervalAnalytics.project_id == project.id
            )
        )
    ).all()
    assert len(intervals) == 1
    assert intervals[0].camera_id is None
    assert intervals[0].active_equipment_count == 1
    assert intervals[0].idle_equipment_count == 0
    assert intervals[0].compliance_status == "NORMAL"

    # Verify live-summary API returns 1 active (NOT 2!)
    resp = await client.get(
        f"/api/v1/projects/{project.id}/live-summary",
        headers=auth_headers_for(admin),
    )
    assert resp.status_code == 200
    eq = resp.json()["equipment_realtime"]
    assert eq["required_total"] == 1
    assert eq["detected_total"] == 1
    assert eq["active_count"] == 1
    assert eq["idle_count"] == 0


@pytest.mark.integration
async def test_live_summary_legacy_per_camera_intervals_not_summed(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    project, stage, cam1, cam2 = await _seed_active_project_with_two_cameras(
        db_session, admin.id
    )

    now = datetime.now(timezone.utc)
    # Two legacy rows (camera_id != None) from old worker ticks
    db_session.add_all(
        [
            CameraIntervalAnalytics(
                project_id=project.id,
                schedule_id=stage.id,
                camera_id=cam1.id,
                interval_start=now - timedelta(minutes=10),
                interval_end=now - timedelta(minutes=5),
                active_equipment_count=3,
                idle_equipment_count=1,
                required_equipment_count=2,
                equipment_summary={},
                compliance_status="WARNING",
            ),
            CameraIntervalAnalytics(
                project_id=project.id,
                schedule_id=stage.id,
                camera_id=cam2.id,
                interval_start=now - timedelta(minutes=4),
                interval_end=now,
                active_equipment_count=2,
                idle_equipment_count=0,
                required_equipment_count=2,
                equipment_summary={},
                compliance_status="NORMAL",
            ),
        ]
    )
    await db_session.flush()

    resp = await client.get(
        f"/api/v1/projects/{project.id}/live-summary",
        headers=auth_headers_for(admin),
    )
    assert resp.status_code == 200
    eq = resp.json()["equipment_realtime"]
    # Must reflect ONLY the latest row (2 active, 0 idle), NOT 3+2=5!
    assert eq["active_count"] == 2
    assert eq["idle_count"] == 0
    assert eq["detected_total"] == 2


@pytest.mark.integration
async def test_camera_snapshots_render_off_event_loop_with_correct_russian_labels(
    client, db_session, make_user, tmp_path: Path
):
    admin = await make_user(roles=["admin"])
    project, _stage, cam1, _cam2 = await _seed_active_project_with_two_cameras(
        db_session, admin.id
    )

    img_path = tmp_path / "snap.jpg"
    img_path.write_bytes(_make_jpeg_bytes())

    monitoring = MonitoringService(db_session)
    await monitoring.record_frame_analysis(
        camera_id=cam1.id,
        project_id=project.id,
        captured_at=datetime.now(timezone.utc),
        image_path=str(img_path),
        detections=[
            {"idx": 0, "class": "truck", "confidence": 0.88, "bbox": [200, 180, 50, 40]},
            {"idx": 1, "class": "dump_truck", "confidence": 0.91, "bbox": [10, 10, 80, 80]},
        ],
        embeddings=[{"idx": 0, "vector": [0.1, 0.2]}, {"idx": 1, "vector": [0.3, 0.4]}],
        commit=False,
    )
    await db_session.flush()

    resp = await client.get(
        f"/api/v1/projects/{project.id}/cameras/snapshots",
        headers=auth_headers_for(admin),
    )
    assert resp.status_code == 200
    snaps = resp.json()
    cam1_snap = next(s for s in snaps if s["camera_id"] == str(cam1.id))
    assert cam1_snap["raw_image_base64"].startswith("data:image/jpeg;base64,")
    assert cam1_snap["annotated_image_base64"].startswith("data:image/jpeg;base64,")
    assert cam1_snap["detection_count"] == 2
    assert cam1_snap["detected_classes_ru"] == ["Грузовик / длинномер", "Самосвал"]


@pytest.mark.integration
async def test_vision_capture_once_writes_unique_files_and_validated_frames(
    db_session, make_user, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings, "STORAGE_DIR", str(tmp_path / "vision_storage"))
    admin = await make_user(roles=["admin"])
    project, _stage, cam1, cam2 = await _seed_active_project_with_two_cameras(
        db_session, admin.id
    )

    jpeg = _make_jpeg_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=jpeg)

    fake_dets = [{"idx": 0, "class": "excavator", "confidence": 0.95, "bbox": [10, 10, 90, 90]}]
    fake_embs = [{"idx": 0, "vector": [0.5, 0.5]}]

    transport = httpx.MockTransport(handler)
    with patch("app.tasks.vision._process_frame_sync", return_value=(fake_dets, fake_embs)):
        async with httpx.AsyncClient(transport=transport) as http_client:
            saved_1 = await capture_active_projects_once(http_client, db_session)
            saved_2 = await capture_active_projects_once(http_client, db_session)

    assert saved_1 >= 2
    assert saved_2 >= 2

    frames = (
        await db_session.scalars(
            select(CameraFrameAnalysis).where(CameraFrameAnalysis.project_id == project.id)
        )
    ).all()
    assert len(frames) == 4
    paths = [f.image_path for f in frames]
    # All 4 captured files must have unique paths (no same-second overwrite)
    assert len(set(paths)) == 4
    assert all(Path(p).exists() for p in paths)


@pytest.mark.integration
async def test_cleanup_old_frames_preserves_report_evidence_and_removes_stale_files(
    db_session, make_user, tmp_path: Path
):
    admin = await make_user(roles=["admin"])
    project, _stage, cam1, _cam2 = await _seed_active_project_with_two_cameras(
        db_session, admin.id
    )

    stale_file = tmp_path / "stale.jpg"
    evidence_file = tmp_path / "evidence.jpg"
    stale_file.write_bytes(b"stale")
    evidence_file.write_bytes(b"evidence")

    old_ts = datetime.now(timezone.utc) - timedelta(hours=2)
    db_session.add_all(
        [
            CameraFrameAnalysis(
                camera_id=cam1.id,
                project_id=project.id,
                captured_at=old_ts,
                image_path=str(stale_file),
                is_saved_for_report=False,
            ),
            CameraFrameAnalysis(
                camera_id=cam1.id,
                project_id=project.id,
                captured_at=old_ts,
                image_path=str(evidence_file),
                is_saved_for_report=True,
            ),
        ]
    )
    await db_session.flush()

    monitoring = MonitoringService(db_session)
    await monitoring.update_worker_config(WorkerRuntimeConfig(frame_retention_minutes=30))
    report = await monitoring.cleanup_frames_by_policy()

    assert report["db_records_deleted"] == 1
    assert report["files_deleted"] == 1
    assert not stale_file.exists()
    assert evidence_file.exists()


@pytest.mark.integration
async def test_vision_capture_isolates_camera_error_and_cleans_up_orphan_jpeg(
    db_session, make_user, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    storage_dir = tmp_path / "isolated_storage"
    monkeypatch.setattr(settings, "STORAGE_DIR", str(storage_dir))
    admin = await make_user(roles=["admin"])
    project, _stage, cam1, cam2 = await _seed_active_project_with_two_cameras(
        db_session, admin.id
    )
    project_id, cam1_id, cam2_id = project.id, cam1.id, cam2.id
    await db_session.commit()

    jpeg = _make_jpeg_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=jpeg)

    fake_dets = [{"idx": 0, "class": "excavator", "confidence": 0.95, "bbox": [10, 10, 90, 90]}]
    fake_embs = [{"idx": 0, "vector": [0.5, 0.5]}]

    def flaky_process(image_path: str):
        if str(cam1_id) in image_path:
            raise RuntimeError("Simulated YOLO failure on cam1")
        return fake_dets, fake_embs

    transport = httpx.MockTransport(handler)
    with patch("app.tasks.vision._process_frame_sync", side_effect=flaky_process):
        async with httpx.AsyncClient(transport=transport) as http_client:
            saved = await capture_active_projects_once(http_client, db_session)

    assert saved == 1
    frames = (
        await db_session.scalars(
            select(CameraFrameAnalysis).where(CameraFrameAnalysis.project_id == project_id)
        )
    ).all()
    assert len(frames) == 1
    assert frames[0].camera_id == cam2_id
    # Only cam2's JPEG remains on disk; cam1's orphan JPEG was cleaned up
    disk_files = list(storage_dir.glob("*.jpg"))
    assert len(disk_files) == 1
    assert str(cam2_id) in disk_files[0].name


@pytest.mark.integration
async def test_multi_camera_first_tick_with_one_frame_per_camera_is_skipped(
    db_session, make_user
):
    admin = await make_user(roles=["admin"])
    project, _stage, cam1, cam2 = await _seed_active_project_with_two_cameras(
        db_session, admin.id
    )

    now = datetime.now(timezone.utc)
    monitoring = MonitoringService(db_session)
    # Only 1 frame per camera (2 frames total across 2 cameras)
    for idx, cam in enumerate((cam1, cam2)):
        await monitoring.record_frame_analysis(
            camera_id=cam.id,
            project_id=project.id,
            captured_at=now - timedelta(seconds=idx),
            image_path=f"/tmp/first_tick_{cam.id}.jpg",
            detections=[{"idx": 0, "class": "excavator", "confidence": 0.9, "bbox": [10, 10, 90, 90]}],
            embeddings=[{"idx": 0, "vector": [1.0, 0.0]}],
            commit=False,
        )
    await db_session.flush()

    cfg = WorkerRuntimeConfig(window_frames_count=10)
    processed = await run_analytics_once(db_session, cfg, now=now)
    assert processed == 0

    intervals = (
        await db_session.scalars(
            select(CameraIntervalAnalytics).where(
                CameraIntervalAnalytics.project_id == project.id
            )
        )
    ).all()
    assert intervals == []


@pytest.mark.integration
async def test_analytics_isolates_project_error_and_rolls_back_cleanly(
    db_session, make_user
):
    from app.services.alert_service import AlertService

    admin = await make_user(roles=["admin"])
    proj_a, _stage_a, cam_a1, _ = await _seed_active_project_with_two_cameras(
        db_session, admin.id
    )
    proj_b, _stage_b, cam_b1, _ = await _seed_active_project_with_two_cameras(
        db_session, admin.id
    )

    now = datetime.now(timezone.utc)
    monitoring = MonitoringService(db_session)
    for proj, cam in ((proj_a, cam_a1), (proj_b, cam_b1)):
        for step, dx in enumerate((0, 40)):
            await monitoring.record_frame_analysis(
                camera_id=cam.id,
                project_id=proj.id,
                captured_at=now - timedelta(seconds=20 - step * 10),
                image_path=f"/tmp/iso_{cam.id}_{step}.jpg",
                detections=[
                    {"idx": 0, "class": "excavator", "confidence": 0.9, "bbox": [100 + dx, 100, 200 + dx, 200]}
                ],
                embeddings=[{"idx": 0, "vector": [1.0, 0.0]}],
                commit=False,
            )
    proj_a_id, proj_b_id = proj_a.id, proj_b.id
    await db_session.commit()

    orig_sync = AlertService.sync_violations

    async def failing_sync(self, project_id, requests, **kwargs):
        if project_id == proj_a_id:
            raise RuntimeError("Simulated DB error on project A")
        return await orig_sync(self, project_id, requests, **kwargs)

    cfg = WorkerRuntimeConfig(window_frames_count=10)
    with patch.object(AlertService, "sync_violations", failing_sync):
        processed = await run_analytics_once(db_session, cfg, now=now)

    assert processed == 1
    intervals_a = (
        await db_session.scalars(
            select(CameraIntervalAnalytics).where(
                CameraIntervalAnalytics.project_id == proj_a_id
            )
        )
    ).all()
    intervals_b = (
        await db_session.scalars(
            select(CameraIntervalAnalytics).where(
                CameraIntervalAnalytics.project_id == proj_b_id
            )
        )
    ).all()
    assert intervals_a == []
    assert len(intervals_b) == 1
