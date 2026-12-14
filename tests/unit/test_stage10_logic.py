from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import uuid

from app.core.alert_rules import aggregate_summary, reconcile_violations
from app.core.imaging import image_file_to_base64
from app.core.utils import calculate_project_progress
from app.core.site_compliance import ComplianceConfig, analyze_project_window
from app.core.vision_tracking import FrameSnapshot, analyze_camera_motion


def _det(idx: int, cls: str, bbox: list[int], conf: float = 0.9) -> dict:
    return {"idx": idx, "class": cls, "confidence": conf, "bbox": bbox}


def test_analyze_camera_motion_tracks_objects_missed_on_frame_zero_as_stationary():
    """Regression: YOLO missing frame 0 must NOT classify a stationary vehicle or crane
    on frames 1..5 as moving (which previously fired false night RED WORK_OFF_SCHEDULE)."""
    night_now = datetime(2026, 6, 1, 21, 0, tzinfo=timezone.utc)  # 00:00 MSK
    frames = [
        [],  # YOLO flicker/miss on frame 0
        [_det(0, "excavator", [100, 100, 200, 200]), _det(1, "tower_crane", [300, 50, 420, 350])],
        [_det(0, "excavator", [101, 100, 201, 200]), _det(1, "tower_crane", [300, 51, 420, 351])],
        [_det(0, "excavator", [100, 101, 200, 201]), _det(1, "tower_crane", [301, 50, 421, 350])],
        [_det(0, "excavator", [100, 100, 200, 200]), _det(1, "tower_crane", [300, 50, 420, 350])],
    ]

    motion = analyze_camera_motion(frames, idle_pixel_threshold=15.0)
    assert motion.idle_by_class == {"excavator": 1}
    assert motion.active_by_class == {"tower_crane": 1}
    assert motion.moving_by_class == {}

    snapshots = [
        FrameSnapshot(uuid.uuid4(), "cam-1", night_now - timedelta(seconds=12 - i * 3), f)
        for i, f in enumerate(frames)
    ]
    analysis = analyze_project_window(
        project_id=uuid.uuid4(),
        schedule_id=uuid.uuid4(),
        stage_status="IN_PROGRESS",
        stage_base_start=night_now - timedelta(days=1),
        is_critical_path=True,
        required_equipment={"excavator": 1, "tower_crane": 1},
        allowed_equipment=[],
        frames=snapshots,
        now=night_now,
    )
    assert analysis.compliance_status == "NORMAL"
    assert analysis.candidate_violations == []


def test_single_frame_static_equipment_flicker_on_last_frame_never_counts_as_moving():
    """Regression: a crane/concrete_pump detected only on the final frame must NOT count as moving."""
    frames = [
        [],
        [],
        [
            _det(0, "tower_crane", [100, 50, 260, 400]),
            _det(1, "mobile_crane", [300, 100, 420, 260]),
            _det(2, "concrete_pump", [450, 150, 580, 290]),
        ],
    ]
    motion = analyze_camera_motion(frames, idle_pixel_threshold=15.0)
    assert motion.active_by_class == {
        "tower_crane": 1,
        "mobile_crane": 1,
        "concrete_pump": 1,
    }
    assert motion.moving_by_class == {}
    assert motion.idle_by_class == {}


def test_offline_camera_single_stale_frame_does_not_inject_ghost_equipment():
    """Regression: 1 pinned stale frame from an offline camera must NOT enter
    deduplicate_equipment_across_cameras and mask real EQUIPMENT_DEFICIT."""
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    cam1_f1 = uuid.uuid4()
    cam1_f2 = uuid.uuid4()
    frames = [
        # Offline cam-2 has only 1 old pinned frame showing an excavator
        FrameSnapshot(
            uuid.uuid4(),
            "cam-2",
            now - timedelta(minutes=20),
            [_det(0, "excavator", [100, 100, 200, 200])],
        ),
        # Online cam-1 has 2 empty fresh frames -> site actually has 0 excavators!
        FrameSnapshot(cam1_f1, "cam-1", now - timedelta(seconds=10), []),
        FrameSnapshot(cam1_f2, "cam-1", now, []),
    ]

    analysis = analyze_project_window(
        project_id=uuid.uuid4(),
        schedule_id=uuid.uuid4(),
        stage_status="IN_PROGRESS",
        stage_base_start=now - timedelta(days=1),
        is_critical_path=True,
        required_equipment={"excavator": 1},
        allowed_equipment=[],
        frames=frames,
        now=now,
    )
    assert analysis.detected_unique_counts == {}
    assert [v.trigger_type for v in analysis.candidate_violations] == ["EQUIPMENT_DEFICIT"]
    assert analysis.candidate_violations[0].severity == "RED"
    assert analysis.candidate_violations[0].trigger_frame_id == cam1_f2


def test_forever_yellow_rules_for_surplus_and_auxiliary_only_idle():
    """Per ТЗ: EQUIPMENT_SURPLUS and idle of ONLY auxiliary (allowed_equipment, non-required)
    machines must be forever-yellow (escalation_hours=None), while required idle escalates."""
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    pid, sid = uuid.uuid4(), uuid.uuid4()

    # Case 1: Active required excavator (4 units -> surplus) + idle auxiliary bulldozer (allowed only)
    # Note: we use bulldozer (not truck/dump_truck which pairs with active excavator).
    frames_aux_idle = [
        FrameSnapshot(
            uuid.uuid4(),
            "cam-1",
            now - timedelta(seconds=40),
            [
                _det(0, "excavator", [10, 10, 80, 80]),
                _det(1, "excavator", [100, 10, 170, 80]),
                _det(2, "excavator", [200, 10, 270, 80]),
                _det(3, "excavator", [300, 10, 370, 80]),
                _det(4, "bulldozer", [420, 10, 490, 80]),
            ],
        ),
        FrameSnapshot(
            uuid.uuid4(),
            "cam-1",
            now,
            [
                _det(0, "excavator", [50, 10, 120, 80]),
                _det(1, "excavator", [140, 10, 210, 80]),
                _det(2, "excavator", [240, 10, 310, 80]),
                _det(3, "excavator", [340, 10, 410, 80]),
                _det(4, "bulldozer", [421, 10, 491, 80]),  # stationary auxiliary
            ],
        ),
    ]
    res_aux = analyze_project_window(
        project_id=pid,
        schedule_id=sid,
        stage_status="IN_PROGRESS",
        stage_base_start=now - timedelta(days=1),
        is_critical_path=False,
        required_equipment={"excavator": 1},
        allowed_equipment=["bulldozer"],
        frames=frames_aux_idle,
        now=now,
        config=ComplianceConfig(
            yellow_to_red_timeout_hours=12,
            min_idle_duration_sec=30,
        ),
    )
    by_type = {v.trigger_type: v for v in res_aux.candidate_violations}
    assert set(by_type.keys()) == {"EQUIPMENT_IDLE", "EQUIPMENT_SURPLUS"}
    assert by_type["EQUIPMENT_IDLE"].severity == "YELLOW"
    assert by_type["EQUIPMENT_IDLE"].escalation_hours is None
    assert by_type["EQUIPMENT_SURPLUS"].severity == "YELLOW"
    assert by_type["EQUIPMENT_SURPLUS"].escalation_hours is None

    # Case 2: Stationary REQUIRED excavator -> EQUIPMENT_IDLE DOES escalate in 12h
    frames_req_idle = [
        FrameSnapshot(
            uuid.uuid4(),
            "cam-1",
            now - timedelta(seconds=40),
            [_det(0, "excavator", [10, 10, 80, 80])],
        ),
        FrameSnapshot(
            uuid.uuid4(),
            "cam-1",
            now,
            [_det(0, "excavator", [11, 10, 81, 80])],
        ),
    ]
    res_req = analyze_project_window(
        project_id=pid,
        schedule_id=sid,
        stage_status="IN_PROGRESS",
        stage_base_start=now - timedelta(days=1),
        is_critical_path=False,
        required_equipment={"excavator": 1},
        allowed_equipment=["bulldozer"],
        frames=frames_req_idle,
        now=now,
        config=ComplianceConfig(
            yellow_to_red_timeout_hours=12,
            min_idle_duration_sec=30,
        ),
    )
    assert len(res_req.candidate_violations) == 1
    assert res_req.candidate_violations[0].trigger_type == "EQUIPMENT_IDLE"
    assert res_req.candidate_violations[0].escalation_hours == 12


def test_red_idle_always_beats_yellow_deficit_in_aggregate_summary_and_clears_escalate_at():
    violations = [
        {
            "type": "EQUIPMENT_DEFICIT",
            "severity": "YELLOW",
            "schedule_id": "s1",
            "frame_id": "f-yellow-deficit",
            "escalate_at": "2026-06-02T12:00:00+00:00",
        },
        {
            "type": "EQUIPMENT_IDLE",
            "severity": "RED",
            "schedule_id": "s1",
            "frame_id": "f-red-idle",
            "escalate_at": None,
        },
    ]
    summary = aggregate_summary(violations)
    assert summary["severity"] == "RED"
    assert summary["trigger_type"] == "EQUIPMENT_IDLE"
    assert summary["frame_id"] == "f-red-idle"

    # Reconciling escalatable YELLOW idle -> forever-yellow (escalate_at=None) clears escalate_at
    merged = reconcile_violations(
        [
            {
                "type": "EQUIPMENT_IDLE",
                "schedule_id": "s1",
                "severity": "YELLOW",
                "created_at": "2026-06-01T08:00:00+00:00",
                "escalate_at": "2026-06-02T08:00:00+00:00",
                "frame_id": "f1",
            }
        ],
        [
            {
                "type": "EQUIPMENT_IDLE",
                "schedule_id": "s1",
                "severity": "YELLOW",
                "created_at": "2026-06-01T09:00:00+00:00",
                "escalate_at": None,
                "frame_id": "f2",
            }
        ],
    )
    assert merged[0]["escalate_at"] is None


def test_calculate_project_progress_uses_min_start_and_max_end():
    @dataclass
    class _Stage:
        base_start_date: datetime
        base_end_date: datetime
        status: str

    t0 = datetime(2026, 6, 1, tzinfo=timezone.utc)
    # Intentionally non-monotonic order: stage 1 starts later and ends later than stage 2
    schedules = [
        _Stage(t0 + timedelta(days=5), t0 + timedelta(days=20), "PLANNED"),
        _Stage(t0, t0 + timedelta(days=10), "COMPLETED"),
    ]
    # Calendar span is min=t0 .. max=t0+20d (20 days). At t0+10d -> elapsed = 50.0%
    _phys, elapsed = calculate_project_progress(schedules, t0 + timedelta(days=10))
    assert elapsed == 50.0


def test_late_arriving_idle_track_measures_duration_from_origin_step_not_frame_zero():
    """Regression: a vehicle appearing only on the last 2 frames (4s span) of a 10-frame (36s)
    window must NOT inherit frame[0]'s timestamp and trigger false EQUIPMENT_IDLE."""
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    frame_times = [now - timedelta(seconds=36 - i * 4) for i in range(10)]
    snapshots = [
        FrameSnapshot(
            uuid.uuid4(),
            "cam-1",
            ts,
            [_det(0, "excavator", [100, 100, 200, 200])] if i >= 8 else [],
        )
        for i, ts in enumerate(frame_times)
    ]

    analysis = analyze_project_window(
        project_id=uuid.uuid4(),
        schedule_id=uuid.uuid4(),
        stage_status="IN_PROGRESS",
        stage_base_start=now - timedelta(days=1),
        is_critical_path=False,
        required_equipment={"excavator": 1},
        allowed_equipment=[],
        frames=snapshots,
        now=now,
        config=ComplianceConfig(min_idle_duration_sec=30),
    )
    assert analysis.idle_by_class == {"excavator": 1}
    assert analysis.idle_window_start_by_class == {"excavator": frame_times[8]}
    assert "EQUIPMENT_IDLE" not in {v.trigger_type for v in analysis.candidate_violations}


def test_image_file_to_base64_detects_mime_types(tmp_path: Path):
    samples = {
        "frame.png": (b"\x89PNG\r\n\x1a\n" + b"\x00" * 16, "data:image/png;base64,"),
        "frame.webp": (b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 8, "data:image/webp;base64,"),
        "frame.bmp": (b"BM" + b"\x00" * 16, "data:image/bmp;base64,"),
        "frame.gif": (b"GIF89a" + b"\x00" * 16, "data:image/gif;base64,"),
        "frame.jpg": (b"\xff\xd8\xff\xe0" + b"\x00" * 16, "data:image/jpeg;base64,"),
    }
    for fname, (payload, expected_prefix) in samples.items():
        path = tmp_path / fname
        path.write_bytes(payload)
        encoded = image_file_to_base64(str(path))
        assert encoded.startswith(expected_prefix), f"{fname} got {encoded[:30]}"
