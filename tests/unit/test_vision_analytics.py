from datetime import datetime, timedelta, timezone
import uuid

from app.core.site_compliance import (
    ComplianceConfig,
    analyze_project_window,
    is_night_work_hours,
)
from app.core.vision_tracking import (
    FrameSnapshot,
    analyze_camera_motion,
    cosine_similarity_safe,
    deduplicate_equipment_across_cameras,
    normalize_class_name,
)


def _det(idx: int, cls: str, bbox: list[int], conf: float = 0.9) -> dict:
    return {"idx": idx, "class": cls, "confidence": conf, "bbox": bbox}


def _emb(idx: int, vector: list[float]) -> dict:
    return {"idx": idx, "vector": vector}


def test_normalize_class_name_maps_ml_aliases_to_canonical_code():
    mapping = {
        "digger": "excavator",
        "excavator": "excavator",
        "flatbed_truck": "truck",
        "truck": "truck",
        "dump_truck": "dump_truck",
    }
    assert normalize_class_name("Digger", mapping) == "excavator"
    assert normalize_class_name("flatbed_truck", mapping) == "truck"
    assert normalize_class_name("dump_truck", mapping) == "dump_truck"
    assert normalize_class_name("  ", mapping) == "unknown"
    assert normalize_class_name(None, mapping) == "unknown"


def test_cosine_similarity_safe_handles_empty_zero_and_mismatched_lengths():
    assert cosine_similarity_safe([], [1.0, 0.0]) == 0.0
    assert cosine_similarity_safe([0.0, 0.0], [1.0, 0.0]) == 0.0
    assert cosine_similarity_safe([1.0, 0.0], [1.0, 0.0, 0.0]) == 0.0
    assert cosine_similarity_safe([1.0, 0.0], [1.0, 0.0]) == 1.0
    assert cosine_similarity_safe([1.0, 0.0], [0.0, 1.0]) == 0.0


def test_two_stationary_excavators_of_same_class_are_both_detected_as_idle():
    """Regression: previously comparing against all detections of the same class
    made >=2 stationary machines 400px apart falsely look active."""
    frames = [
        [
            _det(0, "excavator", [100, 100, 200, 200]),
            _det(1, "excavator", [500, 100, 600, 200]),
        ],
        [
            _det(0, "excavator", [102, 101, 202, 201]),
            _det(1, "excavator", [499, 100, 599, 200]),
        ],
        [
            _det(0, "excavator", [101, 100, 201, 200]),
            _det(1, "excavator", [501, 101, 601, 201]),
        ],
        [
            _det(0, "excavator", [100, 101, 200, 201]),
            _det(1, "excavator", [500, 100, 600, 200]),
        ],
    ]

    motion = analyze_camera_motion(frames, idle_pixel_threshold=15.0)
    assert motion.idle_by_class == {"excavator": 2}
    assert motion.active_by_class == {}


def test_idle_pixel_threshold_is_actually_used():
    """Regression: cfg.idle_pixel_threshold was previously ignored in analytics.py."""
    frames = [
        [_det(0, "excavator", [100, 100, 200, 200])],
        [_det(0, "excavator", [106, 100, 206, 200])],
        [_det(0, "excavator", [112, 100, 212, 200])],  # moved 12px total
    ]

    idle_res = analyze_camera_motion(frames, idle_pixel_threshold=20.0)
    assert idle_res.idle_by_class == {"excavator": 1}
    assert idle_res.active_by_class == {}

    active_res = analyze_camera_motion(frames, idle_pixel_threshold=8.0)
    assert active_res.active_by_class == {"excavator": 1}
    assert active_res.idle_by_class == {}


def test_one_stationary_and_one_moving_excavator_classified_separately():
    frames = [
        [
            _det(0, "excavator", [100, 100, 200, 200]),
            _det(1, "excavator", [500, 100, 600, 200]),
        ],
        [
            _det(0, "excavator", [101, 100, 201, 200]),
            _det(1, "excavator", [540, 100, 640, 200]),
        ],
        [
            _det(0, "excavator", [100, 101, 200, 201]),
            _det(1, "excavator", [580, 100, 680, 200]),
        ],
    ]

    motion = analyze_camera_motion(frames, idle_pixel_threshold=15.0)
    assert motion.idle_by_class == {"excavator": 1}
    assert motion.active_by_class == {"excavator": 1}


def test_static_cranes_are_always_active():
    frames = [
        [_det(0, "tower_crane", [100, 100, 300, 400]), _det(1, "mobile_crane", [400, 100, 500, 250])],
        [_det(0, "tower_crane", [100, 100, 300, 400]), _det(1, "mobile_crane", [400, 100, 500, 250])],
    ]
    motion = analyze_camera_motion(frames, idle_pixel_threshold=15.0)
    assert motion.active_by_class == {"tower_crane": 1, "mobile_crane": 1}
    assert motion.idle_by_class == {}


def test_cross_camera_reid_deduplicates_same_vehicle_and_keeps_distinct_ones():
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    same_vec = [1.0, 0.0, 0.0, 0.0]
    other_vec = [0.0, 1.0, 0.0, 0.0]

    frames_by_cam = {
        "cam-1": [
            FrameSnapshot(
                frame_id=uuid.uuid4(),
                camera_id="cam-1",
                captured_at=now,
                detections=[
                    _det(0, "digger", [10, 10, 110, 110]),
                    _det(1, "dump_truck", [200, 10, 300, 110]),
                ],
                embeddings=[_emb(0, same_vec), _emb(1, other_vec)],
            )
        ],
        "cam-2": [
            FrameSnapshot(
                frame_id=uuid.uuid4(),
                camera_id="cam-2",
                captured_at=now,
                detections=[
                    _det(0, "excavator", [50, 50, 150, 150]),
                ],
                embeddings=[_emb(0, [0.99, 0.05, 0.0, 0.0])],
            )
        ],
    }

    unique = deduplicate_equipment_across_cameras(
        frames_by_cam,
        reid_similarity_threshold=0.78,
        ml_class_to_code={"digger": "excavator", "excavator": "excavator", "dump_truck": "dump_truck"},
    )
    assert unique == {"excavator": 1, "dump_truck": 1}


def test_analyze_project_window_maps_ml_classes_and_pairs_trucks_with_active_excavator():
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    pid, sid = uuid.uuid4(), uuid.uuid4()
    frames = [
        FrameSnapshot(
            frame_id=uuid.uuid4(),
            camera_id="cam-1",
            captured_at=now - timedelta(seconds=10),
            detections=[
                _det(0, "digger", [100, 100, 200, 200]),
                _det(1, "flatbed_truck", [350, 100, 450, 200]),
            ],
            embeddings=[_emb(0, [1.0, 0.0]), _emb(1, [0.0, 1.0])],
        ),
        FrameSnapshot(
            frame_id=uuid.uuid4(),
            camera_id="cam-1",
            captured_at=now,
            detections=[
                _det(0, "digger", [145, 100, 245, 200]),  # moving excavator
                _det(1, "flatbed_truck", [351, 100, 451, 200]),  # stationary truck next to active excavator
            ],
            embeddings=[_emb(0, [1.0, 0.0]), _emb(1, [0.0, 1.0])],
        ),
    ]

    result = analyze_project_window(
        project_id=pid,
        schedule_id=sid,
        stage_status="IN_PROGRESS",
        stage_base_start=now - timedelta(days=1),
        is_critical_path=True,
        required_equipment={"excavator": 1},
        allowed_equipment=["truck"],
        frames=frames,
        now=now,
        ml_class_to_code={"digger": "excavator", "flatbed_truck": "truck"},
        config=ComplianceConfig(idle_pixel_threshold=15.0),
    )

    assert result.compliance_status == "NORMAL"
    assert result.candidate_violations == []
    assert result.total_active == 2
    assert result.total_idle == 0
    assert result.detected_unique_counts == {"excavator": 1, "truck": 1}


def test_analyze_project_window_triggers_all_violation_types_accurately():
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    pid, sid = uuid.uuid4(), uuid.uuid4()
    # Active critical-path stage during working hours: missing bulldozer (RED deficit),
    # 1 moving unauthorized concrete_mixer (mismatch), 4 stationary road_rollers (idle + surplus).
    frames = [
        FrameSnapshot(
            frame_id=uuid.uuid4(),
            camera_id="cam-1",
            captured_at=now - timedelta(seconds=10),
            detections=[
                _det(0, "concrete_mixer", [10, 10, 90, 90]),
                _det(1, "road_roller", [200, 10, 280, 90]),
                _det(2, "road_roller", [350, 10, 430, 90]),
                _det(3, "road_roller", [500, 10, 580, 90]),
                _det(4, "road_roller", [650, 10, 730, 90]),
            ],
        ),
        FrameSnapshot(
            frame_id=uuid.uuid4(),
            camera_id="cam-1",
            captured_at=now,
            detections=[
                _det(0, "concrete_mixer", [60, 10, 140, 90]),  # moved 50px -> active
                _det(1, "road_roller", [201, 10, 281, 90]),
                _det(2, "road_roller", [351, 10, 431, 90]),
                _det(3, "road_roller", [501, 10, 581, 90]),
                _det(4, "road_roller", [651, 10, 731, 90]),
            ],
        ),
    ]

    result = analyze_project_window(
        project_id=pid,
        schedule_id=sid,
        stage_status="IN_PROGRESS",
        stage_base_start=now - timedelta(days=1),
        is_critical_path=True,
        required_equipment={"bulldozer": 1, "road_roller": 1},
        allowed_equipment=[],
        frames=frames,
        now=now,
        config=ComplianceConfig(idle_pixel_threshold=15.0),
    )

    by_type = {v.trigger_type: v for v in result.candidate_violations}
    assert result.compliance_status == "VIOLATION"
    assert set(by_type.keys()) == {
        "EQUIPMENT_DEFICIT",
        "EQUIPMENT_IDLE",
        "EQUIPMENT_MISMATCH",
        "EQUIPMENT_SURPLUS",
    }
    assert by_type["EQUIPMENT_DEFICIT"].severity == "RED"
    assert by_type["EQUIPMENT_IDLE"].severity == "YELLOW"
    assert by_type["EQUIPMENT_MISMATCH"].severity == "YELLOW"
    assert by_type["EQUIPMENT_SURPLUS"].severity == "YELLOW"
    assert result.total_idle == 4
    assert result.total_active == 1


def test_analyze_project_window_reconciles_two_cameras_seeing_same_excavator():
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    pid, sid = uuid.uuid4(), uuid.uuid4()
    shared_vec = [0.8, 0.6, 0.0]

    frames = [
        FrameSnapshot(
            frame_id=uuid.uuid4(),
            camera_id="cam-1",
            captured_at=now - timedelta(seconds=10),
            detections=[_det(0, "excavator", [100, 100, 200, 200])],
            embeddings=[_emb(0, shared_vec)],
        ),
        FrameSnapshot(
            frame_id=uuid.uuid4(),
            camera_id="cam-2",
            captured_at=now - timedelta(seconds=9),
            detections=[_det(0, "excavator", [300, 100, 400, 200])],
            embeddings=[_emb(0, shared_vec)],
        ),
        FrameSnapshot(
            frame_id=uuid.uuid4(),
            camera_id="cam-1",
            captured_at=now - timedelta(seconds=1),
            detections=[_det(0, "excavator", [101, 100, 201, 200])],
            embeddings=[_emb(0, shared_vec)],
        ),
        FrameSnapshot(
            frame_id=uuid.uuid4(),
            camera_id="cam-2",
            captured_at=now,
            detections=[_det(0, "excavator", [301, 100, 401, 200])],
            embeddings=[_emb(0, shared_vec)],
        ),
    ]

    result = analyze_project_window(
        project_id=pid,
        schedule_id=sid,
        stage_status="IN_PROGRESS",
        stage_base_start=now - timedelta(days=1),
        is_critical_path=False,
        required_equipment={"excavator": 1},
        allowed_equipment=[],
        frames=frames,
        now=now,
        config=ComplianceConfig(
            idle_pixel_threshold=15.0,
            reid_similarity_threshold=0.78,
        ),
    )

    assert result.detected_unique_counts == {"excavator": 1}
    assert result.total_idle == 1
    assert result.total_active == 0


def test_fast_moving_vehicle_beyond_assoc_radius_is_not_double_counted():
    """Regression: a single vehicle moving faster than max_assoc_dist on 1 camera
    must count as 1 active vehicle, never 2."""
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    frames = [
        [_det(0, "dump_truck", [10, 10, 70, 70])],
        [_det(0, "dump_truck", [410, 10, 470, 70])],  # moved 400px (> max_assoc_dist=120px)
    ]

    motion = analyze_camera_motion(frames, idle_pixel_threshold=15.0)
    assert motion.active_by_class == {"dump_truck": 1}
    assert motion.idle_by_class == {}

    snapshots = [
        FrameSnapshot(uuid.uuid4(), "cam-1", now - timedelta(seconds=3), frames[0]),
        FrameSnapshot(uuid.uuid4(), "cam-1", now, frames[1]),
    ]
    analysis = analyze_project_window(
        project_id=uuid.uuid4(),
        schedule_id=uuid.uuid4(),
        stage_status="IN_PROGRESS",
        stage_base_start=now - timedelta(days=1),
        is_critical_path=False,
        required_equipment={"dump_truck": 1},
        allowed_equipment=[],
        frames=snapshots,
        now=now,
    )
    assert analysis.total_active == 1
    assert analysis.total_idle == 0
    assert analysis.total_unique == 1


def test_departed_vehicle_produces_zero_phantom_activity():
    """Regression: a vehicle present only in frame[0] that already left the site
    must not produce phantom active counts or false WORK_OFF_SCHEDULE alerts."""
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    frames = [
        [_det(0, "excavator", [100, 100, 200, 200])],
        [],
        [],
        [],
    ]

    motion = analyze_camera_motion(frames, idle_pixel_threshold=15.0)
    assert motion.active_by_class == {}
    assert motion.idle_by_class == {}

    snapshots = [
        FrameSnapshot(uuid.uuid4(), "cam-1", now - timedelta(seconds=30 - i * 10), f)
        for i, f in enumerate(frames)
    ]
    analysis = analyze_project_window(
        project_id=uuid.uuid4(),
        schedule_id=uuid.uuid4(),
        stage_status="PLANNED",
        stage_base_start=now + timedelta(days=3),
        is_critical_path=False,
        required_equipment={},
        allowed_equipment=[],
        frames=snapshots,
        now=now,
    )
    assert analysis.total_active == 0
    assert analysis.total_idle == 0
    assert analysis.candidate_violations == []


def test_cross_camera_reid_matches_at_most_one_detection_per_foreign_camera():
    """Regression: 2 similar-looking excavators on cam-2 must NOT both collapse
    into 1 excavator on cam-1."""
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    identical_vec = [1.0, 0.0, 0.0]

    frames_by_cam = {
        "cam-1": [
            FrameSnapshot(
                uuid.uuid4(),
                "cam-1",
                now,
                detections=[_det(0, "excavator", [10, 10, 110, 110])],
                embeddings=[_emb(0, identical_vec)],
            )
        ],
        "cam-2": [
            # Best frame has 2 excavators; last frame has 0 (tests ReID logic directly without last-frame floor masking)
            FrameSnapshot(
                uuid.uuid4(),
                "cam-2",
                now - timedelta(seconds=3),
                detections=[
                    _det(0, "excavator", [10, 10, 110, 110]),
                    _det(1, "excavator", [300, 10, 400, 110]),
                ],
                embeddings=[_emb(0, identical_vec), _emb(1, identical_vec)],
            ),
            FrameSnapshot(uuid.uuid4(), "cam-2", now, detections=[], embeddings=[]),
        ],
    }

    unique = deduplicate_equipment_across_cameras(
        frames_by_cam, reid_similarity_threshold=0.78
    )
    assert unique == {"excavator": 2}


def test_nan_and_inf_in_embeddings_and_bboxes_are_handled_safely():
    assert cosine_similarity_safe([float("nan"), 1.0], [1.0, 1.0]) == 0.0
    assert cosine_similarity_safe([float("inf"), 1.0], [1.0, 1.0]) == 0.0
    assert cosine_similarity_safe([1e308, 1e308], [1e308, 1e308]) == 0.0
    assert cosine_similarity_safe(["bad", 1.0], [1.0, 1.0]) == 0.0

    bad_frames = [
        [
            _det(0, "excavator", [float("nan"), 0, 100, 100]),
            _det(1, "excavator", [100, 100, 200, 200]),
        ],
        [
            _det(0, "excavator", [float("inf"), 0, 100, 100]),
            _det(1, "excavator", [101, 100, 201, 200]),
        ],
    ]
    motion = analyze_camera_motion(bad_frames, idle_pixel_threshold=15.0)
    assert motion.idle_by_class == {"excavator": 1}
    assert motion.active_by_class == {}


def test_yellow_to_red_timeout_hours_overrides_all_yellow_violations():
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    # 1 stationary excavator (idle), 1 unauthorized crane (mismatch), 4 dump_trucks when 1 required (surplus),
    # 0 bulldozers when 1 required (non-critical deficit)
    dets = [
        _det(0, "excavator", [10, 10, 80, 80]),
        _det(1, "tower_crane", [100, 10, 170, 80]),
        _det(2, "dump_truck", [200, 10, 260, 70]),
        _det(3, "dump_truck", [300, 10, 360, 70]),
        _det(4, "dump_truck", [400, 10, 460, 70]),
        _det(5, "dump_truck", [500, 10, 560, 70]),
    ]
    frames = [
        FrameSnapshot(uuid.uuid4(), "cam-1", now - timedelta(seconds=10), dets),
        FrameSnapshot(uuid.uuid4(), "cam-1", now, dets),
    ]
    analysis = analyze_project_window(
        project_id=uuid.uuid4(),
        schedule_id=uuid.uuid4(),
        stage_status="IN_PROGRESS",
        stage_base_start=now - timedelta(days=1),
        is_critical_path=False,
        required_equipment={"excavator": 1, "dump_truck": 1, "bulldozer": 1},
        allowed_equipment=[],
        frames=frames,
        now=now,
        config=ComplianceConfig(yellow_to_red_timeout_hours=9),
    )
    by_type = {v.trigger_type: v for v in analysis.candidate_violations}
    assert set(by_type.keys()) == {
        "EQUIPMENT_DEFICIT",
        "EQUIPMENT_IDLE",
        "EQUIPMENT_MISMATCH",
        "EQUIPMENT_SURPLUS",
    }
    for vtype in ("EQUIPMENT_DEFICIT", "EQUIPMENT_IDLE", "EQUIPMENT_MISMATCH"):
        assert by_type[vtype].severity == "YELLOW"
        assert by_type[vtype].escalation_hours == 9
    # Per ТЗ, EQUIPMENT_SURPLUS is "forever yellow" (never escalates to RED)
    assert by_type["EQUIPMENT_SURPLUS"].severity == "YELLOW"
    assert by_type["EQUIPMENT_SURPLUS"].escalation_hours is None


def test_planned_stage_never_fires_deficit_and_fires_work_off_schedule_only_when_active():
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    pid, sid = uuid.uuid4(), uuid.uuid4()

    empty_frames = [
        FrameSnapshot(uuid.uuid4(), "cam-1", now - timedelta(seconds=10), []),
        FrameSnapshot(uuid.uuid4(), "cam-1", now, []),
    ]
    empty_res = analyze_project_window(
        project_id=pid,
        schedule_id=sid,
        stage_status="PLANNED",
        stage_base_start=now + timedelta(days=5),
        is_critical_path=True,
        required_equipment={"excavator": 2},
        allowed_equipment=[],
        frames=empty_frames,
        now=now,
    )
    assert empty_res.compliance_status == "NORMAL"
    assert empty_res.candidate_violations == []

    active_frames = [
        FrameSnapshot(uuid.uuid4(), "cam-1", now - timedelta(seconds=10), [_det(0, "excavator", [10, 10, 90, 90])]),
        FrameSnapshot(uuid.uuid4(), "cam-1", now, [_det(0, "excavator", [80, 10, 160, 90])]),
    ]
    active_res = analyze_project_window(
        project_id=pid,
        schedule_id=sid,
        stage_status="PLANNED",
        stage_base_start=now + timedelta(days=5),
        is_critical_path=True,
        required_equipment={"excavator": 2},
        allowed_equipment=[],
        frames=active_frames,
        now=now,
    )
    assert [v.trigger_type for v in active_res.candidate_violations] == ["WORK_OFF_SCHEDULE"]
    assert active_res.candidate_violations[0].severity == "RED"
    assert active_res.candidate_violations[0].details["reason"] == "BEFORE_STAGE_START"


def test_night_work_hours_fires_red_work_off_schedule_and_suppresses_deficit_and_idle():
    # 21:00 UTC == 00:00 Europe/Moscow (night, outside 07:00-22:00)
    night_now = datetime(2026, 6, 1, 21, 0, tzinfo=timezone.utc)
    assert is_night_work_hours(night_now, site_timezone="Europe/Moscow", work_day_start_hour=7, work_day_end_hour=22) is True
    # 24/7 mode (start == end) is never night
    assert is_night_work_hours(night_now, site_timezone="Europe/Moscow", work_day_start_hour=0, work_day_end_hour=0) is False

    pid, sid = uuid.uuid4(), uuid.uuid4()

    # Empty / stationary site at night -> NORMAL (no false RED deficit or YELLOW idle!)
    quiet_frames = [
        FrameSnapshot(uuid.uuid4(), "cam-1", night_now - timedelta(seconds=40), [_det(0, "excavator", [10, 10, 90, 90])]),
        FrameSnapshot(uuid.uuid4(), "cam-1", night_now, [_det(0, "excavator", [11, 10, 91, 90])]),
    ]
    quiet_res = analyze_project_window(
        project_id=pid,
        schedule_id=sid,
        stage_status="IN_PROGRESS",
        stage_base_start=night_now - timedelta(days=1),
        is_critical_path=True,
        required_equipment={"excavator": 2, "bulldozer": 1},
        allowed_equipment=[],
        frames=quiet_frames,
        now=night_now,
        config=ComplianceConfig(
            work_day_start_hour=7,
            work_day_end_hour=22,
            site_timezone="Europe/Moscow",
        ),
    )
    assert quiet_res.compliance_status == "NORMAL"
    assert quiet_res.candidate_violations == []

    # Active equipment at night -> RED WORK_OFF_SCHEDULE (reason=NIGHT_HOURS)
    noisy_frames = [
        FrameSnapshot(uuid.uuid4(), "cam-1", night_now - timedelta(seconds=10), [_det(0, "excavator", [10, 10, 90, 90])]),
        FrameSnapshot(uuid.uuid4(), "cam-1", night_now, [_det(0, "excavator", [90, 10, 170, 90])]),
    ]
    noisy_res = analyze_project_window(
        project_id=pid,
        schedule_id=sid,
        stage_status="IN_PROGRESS",
        stage_base_start=night_now - timedelta(days=1),
        is_critical_path=True,
        required_equipment={"excavator": 2},
        allowed_equipment=[],
        frames=noisy_frames,
        now=night_now,
        config=ComplianceConfig(
            work_day_start_hour=7,
            work_day_end_hour=22,
            site_timezone="Europe/Moscow",
        ),
    )
    assert noisy_res.compliance_status == "VIOLATION"
    assert [v.trigger_type for v in noisy_res.candidate_violations] == ["WORK_OFF_SCHEDULE"]
    assert noisy_res.candidate_violations[0].severity == "RED"
    assert noisy_res.candidate_violations[0].details["reason"] == "NIGHT_HOURS"


def test_concrete_pump_is_treated_as_static_active_equipment():
    frames = [
        [_det(0, "concrete_pump", [100, 100, 260, 260])],
        [_det(0, "concrete_pump", [100, 100, 260, 260])],
    ]
    motion = analyze_camera_motion(frames, idle_pixel_threshold=15.0)
    assert motion.active_by_class == {"concrete_pump": 1}
    assert motion.idle_by_class == {}


def test_min_idle_duration_sec_and_offending_camera_frame_attribution():
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    pid, sid = uuid.uuid4(), uuid.uuid4()
    cam1_frame_2 = uuid.uuid4()
    cam2_frame_2 = uuid.uuid4()

    # cam-1 sees stationary excavator + unauthorized crane over 15s; cam-2 is empty 1s later
    frames = [
        FrameSnapshot(
            uuid.uuid4(),
            "cam-1",
            now - timedelta(seconds=16),
            [_det(0, "excavator", [10, 10, 90, 90]), _det(1, "tower_crane", [200, 10, 300, 200])],
        ),
        FrameSnapshot(uuid.uuid4(), "cam-2", now - timedelta(seconds=15), []),
        FrameSnapshot(
            cam1_frame_2,
            "cam-1",
            now - timedelta(seconds=1),
            [_det(0, "excavator", [11, 10, 91, 90]), _det(1, "tower_crane", [200, 10, 300, 200])],
        ),
        FrameSnapshot(cam2_frame_2, "cam-2", now, []),
    ]

    # With min_idle_duration_sec=30 and no persisted duration -> 15s < 30s -> NO EQUIPMENT_IDLE yet
    short_res = analyze_project_window(
        project_id=pid,
        schedule_id=sid,
        stage_status="IN_PROGRESS",
        stage_base_start=now - timedelta(days=1),
        is_critical_path=False,
        required_equipment={"excavator": 1},
        allowed_equipment=[],
        frames=frames,
        now=now,
        config=ComplianceConfig(min_idle_duration_sec=30),
    )
    short_by_type = {v.trigger_type: v for v in short_res.candidate_violations}
    assert "EQUIPMENT_IDLE" not in short_by_type
    # Mismatch frame must point to cam-1 (where tower_crane actually is), NOT cam-2 empty frame!
    assert short_by_type["EQUIPMENT_MISMATCH"].trigger_frame_id == cam1_frame_2

    # With persisted idle duration 35s >= 30s -> EQUIPMENT_IDLE triggers and points to cam-1!
    long_res = analyze_project_window(
        project_id=pid,
        schedule_id=sid,
        stage_status="IN_PROGRESS",
        stage_base_start=now - timedelta(days=1),
        is_critical_path=False,
        required_equipment={"excavator": 1},
        allowed_equipment=[],
        frames=frames,
        now=now,
        idle_duration_by_class={"excavator": 35.0},
        config=ComplianceConfig(min_idle_duration_sec=30),
    )
    long_by_type = {v.trigger_type: v for v in long_res.candidate_violations}
    assert "EQUIPMENT_IDLE" in long_by_type
    assert long_by_type["EQUIPMENT_IDLE"].trigger_frame_id == cam1_frame_2


def test_stationary_crane_and_concrete_pump_at_night_do_not_trigger_work_off_schedule():
    """Regression: static equipment standing motionless at night or on PLANNED stages
    must NOT trigger false RED WORK_OFF_SCHEDULE alerts; moving cranes must."""
    night_now = datetime(2026, 6, 1, 21, 0, tzinfo=timezone.utc)  # 00:00 Europe/Moscow
    pid, sid = uuid.uuid4(), uuid.uuid4()

    stationary_static_frames = [
        FrameSnapshot(
            uuid.uuid4(),
            "cam-1",
            night_now - timedelta(seconds=10),
            [
                _det(0, "tower_crane", [100, 50, 260, 400]),
                _det(1, "concrete_pump", [300, 200, 440, 320]),
            ],
        ),
        FrameSnapshot(
            uuid.uuid4(),
            "cam-1",
            night_now,
            [
                _det(0, "tower_crane", [101, 50, 261, 400]),
                _det(1, "concrete_pump", [300, 201, 440, 321]),
            ],
        ),
    ]
    night_res = analyze_project_window(
        project_id=pid,
        schedule_id=sid,
        stage_status="IN_PROGRESS",
        stage_base_start=night_now - timedelta(days=1),
        is_critical_path=True,
        required_equipment={"tower_crane": 1},
        allowed_equipment=[],
        frames=stationary_static_frames,
        now=night_now,
    )
    assert night_res.compliance_status == "NORMAL"
    assert night_res.candidate_violations == []

    # Same stationary tower_crane on PLANNED stage during daytime -> also NORMAL
    day_now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    planned_frames = [
        FrameSnapshot(uuid.uuid4(), "cam-1", day_now - timedelta(seconds=10), [_det(0, "tower_crane", [100, 50, 260, 400])]),
        FrameSnapshot(uuid.uuid4(), "cam-1", day_now, [_det(0, "tower_crane", [100, 50, 260, 400])]),
    ]
    planned_res = analyze_project_window(
        project_id=pid,
        schedule_id=sid,
        stage_status="PLANNED",
        stage_base_start=day_now + timedelta(days=3),
        is_critical_path=True,
        required_equipment={"tower_crane": 1},
        allowed_equipment=[],
        frames=planned_frames,
        now=day_now,
    )
    assert planned_res.compliance_status == "NORMAL"
    assert planned_res.candidate_violations == []

    # Moving mobile_crane at night -> RED WORK_OFF_SCHEDULE
    moving_crane_frames = [
        FrameSnapshot(uuid.uuid4(), "cam-1", night_now - timedelta(seconds=10), [_det(0, "mobile_crane", [100, 100, 220, 220])]),
        FrameSnapshot(uuid.uuid4(), "cam-1", night_now, [_det(0, "mobile_crane", [180, 100, 300, 220])]),
    ]
    moving_res = analyze_project_window(
        project_id=pid,
        schedule_id=sid,
        stage_status="IN_PROGRESS",
        stage_base_start=night_now - timedelta(days=1),
        is_critical_path=True,
        required_equipment={"mobile_crane": 1},
        allowed_equipment=[],
        frames=moving_crane_frames,
        now=night_now,
    )
    assert [v.trigger_type for v in moving_res.candidate_violations] == ["WORK_OFF_SCHEDULE"]
    assert moving_res.candidate_violations[0].severity == "RED"
    assert moving_res.candidate_violations[0].details["reason"] == "NIGHT_HOURS"
