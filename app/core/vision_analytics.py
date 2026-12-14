from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
from typing import Any
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.utils import ensure_utc
from app.schemas.alerts import AlertTriggerRequest

STATIC_EQUIPMENT_CLASSES: frozenset[str] = frozenset({
    "mobile_crane",
    "tower_crane",
    "concrete_pump",
})
TRUCK_PAIR_CLASSES: tuple[str, ...] = ("dump_truck", "truck")
ASPECT_RATIO_IDLE_TOLERANCE: float = 0.05


def is_night_work_hours(
    now: datetime,
    *,
    site_timezone: str = "Europe/Moscow",
    work_day_start_hour: int = 7,
    work_day_end_hour: int = 22,
) -> bool:
    """Return True when `now` falls outside the site's permitted working hours.

    When `work_day_start_hour == work_day_end_hour`, 24/7 operation is assumed (always False).
    """
    if work_day_start_hour == work_day_end_hour:
        return False

    now_utc = ensure_utc(now)
    if now_utc is None:
        return False

    try:
        tz = ZoneInfo(site_timezone)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        tz = timezone.utc

    local_hour = now_utc.astimezone(tz).hour
    if work_day_start_hour < work_day_end_hour:
        return local_hour < work_day_start_hour or local_hour >= work_day_end_hour
    # Overnight permitted shift (e.g., 20:00 -> 06:00)
    return work_day_end_hour <= local_hour < work_day_start_hour


@dataclass(slots=True, frozen=True)
class FrameSnapshot:
    """Lightweight immutable representation of a processed camera frame."""

    frame_id: uuid.UUID
    camera_id: str
    captured_at: datetime
    detections: list[dict[str, Any]]
    embeddings: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class MotionCounts:
    active_by_class: dict[str, int]
    idle_by_class: dict[str, int]
    moving_by_class: dict[str, int] = field(default_factory=dict)
    idle_origin_step_by_class: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True, frozen=True)
class ProjectWindowAnalysis:
    active_by_class: dict[str, int]
    idle_by_class: dict[str, int]
    detected_unique_counts: dict[str, int]
    total_active: int
    total_idle: int
    total_unique: int
    total_required: int
    compliance_status: str
    equipment_summary: dict[str, Any]
    candidate_violations: list[AlertTriggerRequest]
    notes: str
    idle_window_start_by_class: dict[str, datetime] = field(default_factory=dict)


@dataclass(slots=True)
class _ParsedDetection:
    cls_name: str
    cx: float
    cy: float
    width: float
    height: float
    aspect_ratio: float


@dataclass(slots=True)
class _Track:
    cls_name: str
    origin_cx: float
    origin_cy: float
    origin_w: float
    origin_h: float
    origin_ar: float
    last_cx: float
    last_cy: float
    last_ar: float
    origin_step: int = 0
    max_displacement: float = 0.0
    matched_steps: int = 0
    matched_on_last: bool = False


def normalize_class_name(
    raw_class: str | None,
    ml_class_to_code: Mapping[str, str] | None = None,
) -> str:
    """Normalize ML class name to canonical EquipmentType.code."""
    if not raw_class or not isinstance(raw_class, str):
        return "unknown"
    cleaned = raw_class.strip().lower()
    if not cleaned:
        return "unknown"
    if ml_class_to_code:
        mapped = ml_class_to_code.get(cleaned)
        if mapped:
            return mapped.strip().lower()
    return cleaned


def cosine_similarity_safe(vec_a: Sequence[Any], vec_b: Sequence[Any]) -> float:
    """Compute cosine similarity safely, rejecting empty, mismatched, non-numeric, or non-finite vectors."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = 0.0
    norm_a_sq = 0.0
    norm_b_sq = 0.0
    for a, b in zip(vec_a, vec_b, strict=True):
        try:
            fa = float(a)
            fb = float(b)
        except (TypeError, ValueError):
            return 0.0
        if not (math.isfinite(fa) and math.isfinite(fb)):
            return 0.0
        dot += fa * fb
        norm_a_sq += fa * fa
        norm_b_sq += fb * fb
    if not (math.isfinite(dot) and math.isfinite(norm_a_sq) and math.isfinite(norm_b_sq)):
        return 0.0
    if norm_a_sq <= 0.0 or norm_b_sq <= 0.0:
        return 0.0
    result = dot / (math.sqrt(norm_a_sq) * math.sqrt(norm_b_sq))
    return result if math.isfinite(result) else 0.0


def _parse_detection(
    det: Mapping[str, Any],
    ml_class_to_code: Mapping[str, str] | None = None,
) -> _ParsedDetection | None:
    bbox = det.get("bbox")
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        return None
    try:
        x1, y1, x2, y2 = (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(coord) for coord in (x1, y1, x2, y2)):
        return None

    cls_name = normalize_class_name(det.get("class"), ml_class_to_code)
    width = max(abs(x2 - x1), 1.0)
    height = max(abs(y2 - y1), 1.0)
    return _ParsedDetection(
        cls_name=cls_name,
        cx=(x1 + x2) / 2.0,
        cy=(y1 + y2) / 2.0,
        width=width,
        height=height,
        aspect_ratio=width / height,
    )


def analyze_camera_motion(
    camera_frames: Sequence[Sequence[Mapping[str, Any]]],
    *,
    idle_pixel_threshold: float = 15.0,
    ml_class_to_code: Mapping[str, str] | None = None,
) -> MotionCounts:
    """Track each vehicle step-by-step across a single camera's frame window.

    Uses greedy 1-to-1 nearest-neighbor association per frame step so >=2 stationary
    vehicles of the same class never interfere with each other's displacement.
    Only vehicles present on the final frame are classified (so departed vehicles do
    not produce phantom counts and fast-moving vehicles are never double-counted).
    """
    if len(camera_frames) < 2:
        return MotionCounts(active_by_class={}, idle_by_class={})

    parsed_frames: list[list[_ParsedDetection]] = [
        [p for d in frame if (p := _parse_detection(d, ml_class_to_code)) is not None]
        for frame in camera_frames
    ]

    tracks: list[_Track] = [
        _Track(
            cls_name=d.cls_name,
            origin_cx=d.cx,
            origin_cy=d.cy,
            origin_w=d.width,
            origin_h=d.height,
            origin_ar=d.aspect_ratio,
            last_cx=d.cx,
            last_cy=d.cy,
            last_ar=d.aspect_ratio,
        )
        for d in parsed_frames[0]
    ]

    total_steps = len(parsed_frames) - 1
    matched_last_det_indices: set[int] = set()

    for step_idx, frame_dets in enumerate(parsed_frames[1:], start=1):
        is_last = step_idx == total_steps
        candidates: list[tuple[float, int, int]] = []

        for t_idx, track in enumerate(tracks):
            max_assoc_dist = max(idle_pixel_threshold * 5.0, 2.0 * max(track.origin_w, track.origin_h))
            for d_idx, det in enumerate(frame_dets):
                if det.cls_name != track.cls_name:
                    continue
                step_dist = math.hypot(det.cx - track.last_cx, det.cy - track.last_cy)
                if step_dist <= max_assoc_dist:
                    candidates.append((step_dist, t_idx, d_idx))

        candidates.sort(key=lambda item: item[0])
        used_tracks: set[int] = set()
        used_dets: set[int] = set()

        for _step_dist, t_idx, d_idx in candidates:
            if t_idx in used_tracks or d_idx in used_dets:
                continue
            used_tracks.add(t_idx)
            used_dets.add(d_idx)

            track = tracks[t_idx]
            det = frame_dets[d_idx]
            track.last_cx = det.cx
            track.last_cy = det.cy
            track.last_ar = det.aspect_ratio
            origin_disp = math.hypot(det.cx - track.origin_cx, det.cy - track.origin_cy)
            if origin_disp > track.max_displacement:
                track.max_displacement = origin_disp
            track.matched_steps += 1
            if is_last:
                track.matched_on_last = True

        if is_last:
            matched_last_det_indices = used_dets
        else:
            # Spawn tracks for detections first seen on intermediate frames (e.g. missed by YOLO on frame 0)
            for d_idx, det in enumerate(frame_dets):
                if d_idx not in used_dets:
                    tracks.append(
                        _Track(
                            cls_name=det.cls_name,
                            origin_cx=det.cx,
                            origin_cy=det.cy,
                            origin_w=det.width,
                            origin_h=det.height,
                            origin_ar=det.aspect_ratio,
                            last_cx=det.cx,
                            last_cy=det.cy,
                            last_ar=det.aspect_ratio,
                            origin_step=step_idx,
                        )
                    )

    active_by_class: dict[str, int] = {}
    idle_by_class: dict[str, int] = {}
    moving_by_class: dict[str, int] = {}
    idle_origin_step_by_class: dict[str, int] = {}

    # Classify tracked vehicles still present on the final frame
    for track in tracks:
        if not track.matched_on_last:
            continue

        available_steps = max(1, total_steps - track.origin_step)
        track_min_steps = max(1, (available_steps + 1) // 2)
        motion_threshold = max(float(idle_pixel_threshold), 0.04 * min(track.origin_w, track.origin_h))
        ar_diff = abs(track.last_ar - track.origin_ar) / track.origin_ar
        is_stationary = (
            track.matched_steps >= track_min_steps
            and track.max_displacement < motion_threshold
            and ar_diff < ASPECT_RATIO_IDLE_TOLERANCE
        )

        if track.cls_name in STATIC_EQUIPMENT_CLASSES:
            active_by_class[track.cls_name] = active_by_class.get(track.cls_name, 0) + 1
            if not is_stationary:
                moving_by_class[track.cls_name] = moving_by_class.get(track.cls_name, 0) + 1
            continue

        if is_stationary:
            idle_by_class[track.cls_name] = idle_by_class.get(track.cls_name, 0) + 1
            prev_origin = idle_origin_step_by_class.get(track.cls_name)
            if prev_origin is None or track.origin_step < prev_origin:
                idle_origin_step_by_class[track.cls_name] = track.origin_step
        else:
            active_by_class[track.cls_name] = active_by_class.get(track.cls_name, 0) + 1
            moving_by_class[track.cls_name] = moving_by_class.get(track.cls_name, 0) + 1

    # Vehicles unmatched on the final frame (fast-moving or newly arrived) count once as active;
    # never treat a single-frame static equipment flicker (crane/concrete_pump) as moving.
    for d_idx, det in enumerate(parsed_frames[-1]):
        if d_idx not in matched_last_det_indices:
            active_by_class[det.cls_name] = active_by_class.get(det.cls_name, 0) + 1
            if det.cls_name not in STATIC_EQUIPMENT_CLASSES:
                moving_by_class[det.cls_name] = moving_by_class.get(det.cls_name, 0) + 1

    return MotionCounts(
        active_by_class=active_by_class,
        idle_by_class=idle_by_class,
        moving_by_class=moving_by_class,
        idle_origin_step_by_class=idle_origin_step_by_class,
    )


def deduplicate_equipment_across_cameras(
    frames_by_camera: Mapping[str, Sequence[FrameSnapshot]],
    *,
    reid_similarity_threshold: float = 0.78,
    ml_class_to_code: Mapping[str, str] | None = None,
) -> dict[str, int]:
    """Deduplicate vehicles visible simultaneously across different cameras via ReID embeddings.

    Enforces at most one 1-to-1 match per foreign camera per vehicle so two distinct
    same-class machines on camera B cannot both collapse into one machine on camera A.
    """
    latest_items: list[tuple[str, str, list[Any]]] = []

    for cam_id, cam_frames in frames_by_camera.items():
        if not cam_frames:
            continue
        recent_frames = cam_frames[-3:] if len(cam_frames) >= 3 else cam_frames
        best_frame = max(recent_frames, key=lambda f: len(f.detections))

        emb_by_idx: dict[int, list[Any]] = {}
        for pos, emb in enumerate(best_frame.embeddings):
            if isinstance(emb, Mapping):
                idx_key = emb.get("idx", pos)
                vec = emb.get("vector")
                if isinstance(idx_key, int) and isinstance(vec, list):
                    emb_by_idx[idx_key] = vec

        for pos, det in enumerate(best_frame.detections):
            cls_name = normalize_class_name(det.get("class"), ml_class_to_code)
            det_idx = det.get("idx", pos)
            vec = emb_by_idx.get(det_idx, []) if isinstance(det_idx, int) else []
            latest_items.append((cam_id, cls_name, vec))

    unique_counts: dict[str, int] = {}
    merged_indices: set[int] = set()

    for i, (cam_i, cls_i, vec_i) in enumerate(latest_items):
        if i in merged_indices:
            continue
        unique_counts[cls_i] = unique_counts.get(cls_i, 0) + 1
        merged_indices.add(i)

        # Pick at most one best-matching unmerged detection per foreign camera
        best_per_cam: dict[str, tuple[float, int]] = {}
        for j in range(i + 1, len(latest_items)):
            if j in merged_indices:
                continue
            cam_j, cls_j, vec_j = latest_items[j]
            if cls_j != cls_i or cam_j == cam_i:
                continue
            sim = cosine_similarity_safe(vec_i, vec_j)
            if sim >= reid_similarity_threshold:
                prev = best_per_cam.get(cam_j)
                if prev is None or sim > prev[0]:
                    best_per_cam[cam_j] = (sim, j)

        for _sim, best_j in best_per_cam.values():
            merged_indices.add(best_j)

    # Lower bound: a single camera's latest frame cannot have more machines of a class than total unique
    for cam_frames in frames_by_camera.values():
        if not cam_frames:
            continue
        cam_class_counts: dict[str, int] = {}
        for det in cam_frames[-1].detections:
            cls_name = normalize_class_name(det.get("class"), ml_class_to_code)
            cam_class_counts[cls_name] = cam_class_counts.get(cls_name, 0) + 1
        for cls_name, cnt in cam_class_counts.items():
            unique_counts[cls_name] = max(unique_counts.get(cls_name, 0), cnt)

    return unique_counts


def _find_latest_frame_for_cameras(
    frames: Sequence[FrameSnapshot],
    camera_ids: set[str],
) -> uuid.UUID | None:
    if camera_ids:
        for frame in reversed(frames):
            if frame.camera_id in camera_ids:
                return frame.frame_id
    return frames[-1].frame_id if frames else None


def _find_latest_frame_with_classes(
    frames: Sequence[FrameSnapshot],
    target_classes: set[str],
    ml_class_to_code: Mapping[str, str] | None,
) -> uuid.UUID | None:
    if target_classes:
        for frame in reversed(frames):
            for det in frame.detections:
                if normalize_class_name(det.get("class"), ml_class_to_code) in target_classes:
                    return frame.frame_id
    return frames[-1].frame_id if frames else None


def analyze_project_window(
    *,
    project_id: uuid.UUID,
    schedule_id: uuid.UUID,
    stage_status: str,
    stage_base_start: datetime,
    is_critical_path: bool,
    required_equipment: Mapping[str, int],
    allowed_equipment: Sequence[str],
    frames: Sequence[FrameSnapshot],
    now: datetime,
    idle_pixel_threshold: float = 15.0,
    reid_similarity_threshold: float = 0.78,
    ml_class_to_code: Mapping[str, str] | None = None,
    yellow_to_red_timeout_hours: int | None = None,
    deficit_escalation_hours: int = 12,
    idle_escalation_hours: int = 24,
    mismatch_escalation_hours: int = 8,
    min_idle_duration_sec: int = 0,
    idle_duration_by_class: Mapping[str, float] | None = None,
    work_day_start_hour: int = 7,
    work_day_end_hour: int = 22,
    site_timezone: str = "Europe/Moscow",
    enforce_work_hours: bool = True,
) -> ProjectWindowAnalysis:
    """Pure functional evaluation of a project's frame window -> equipment counts & alert candidates."""
    effective_deficit_hours = (
        yellow_to_red_timeout_hours
        if yellow_to_red_timeout_hours is not None
        else deficit_escalation_hours
    )
    effective_idle_hours = (
        yellow_to_red_timeout_hours
        if yellow_to_red_timeout_hours is not None
        else idle_escalation_hours
    )
    effective_mismatch_hours = (
        yellow_to_red_timeout_hours
        if yellow_to_red_timeout_hours is not None
        else mismatch_escalation_hours
    )
    # Per ТЗ, EQUIPMENT_SURPLUS is "forever yellow" (never auto-escalates to RED)
    effective_surplus_hours: int | None = None
    frames_by_cam: dict[str, list[FrameSnapshot]] = {}
    for frame in frames:
        frames_by_cam.setdefault(frame.camera_id, []).append(frame)

    # Exclude offline cameras with only 1 stale/pinned frame so they cannot inject "ghost equipment"
    eligible_frames_by_cam = {
        cam_id: cam_frames
        for cam_id, cam_frames in frames_by_cam.items()
        if len(cam_frames) >= 2
    }
    eligible_cam_ids = set(eligible_frames_by_cam.keys())
    eligible_frames = [f for f in frames if f.camera_id in eligible_cam_ids] or list(frames)

    raw_active: dict[str, int] = {}
    raw_idle: dict[str, int] = {}
    raw_moving: dict[str, int] = {}
    moving_camera_ids: set[str] = set()
    idle_camera_ids_by_class: dict[str, set[str]] = {}
    window_span_by_class: dict[str, float] = {}
    idle_window_start_by_class: dict[str, datetime] = {}

    for cam_id, cam_frames in eligible_frames_by_cam.items():
        motion = analyze_camera_motion(
            [f.detections for f in cam_frames],
            idle_pixel_threshold=idle_pixel_threshold,
            ml_class_to_code=ml_class_to_code,
        )
        last_ts = ensure_utc(cam_frames[-1].captured_at)

        if motion.moving_by_class:
            moving_camera_ids.add(cam_id)
        for cls_name, cnt in motion.active_by_class.items():
            raw_active[cls_name] = raw_active.get(cls_name, 0) + cnt
        for cls_name, cnt in motion.moving_by_class.items():
            raw_moving[cls_name] = raw_moving.get(cls_name, 0) + cnt
        for cls_name, cnt in motion.idle_by_class.items():
            raw_idle[cls_name] = raw_idle.get(cls_name, 0) + cnt
            idle_camera_ids_by_class.setdefault(cls_name, set()).add(cam_id)
            origin_step = motion.idle_origin_step_by_class.get(cls_name, 0)
            origin_step = max(0, min(origin_step, len(cam_frames) - 1))
            cls_first_ts = ensure_utc(cam_frames[origin_step].captured_at)
            cls_span_sec = (
                max((last_ts - cls_first_ts).total_seconds(), 0.0)
                if cls_first_ts is not None and last_ts is not None
                else 0.0
            )
            window_span_by_class[cls_name] = max(
                window_span_by_class.get(cls_name, 0.0), cls_span_sec
            )
            if cls_first_ts is not None:
                prev_start = idle_window_start_by_class.get(cls_name)
                if prev_start is None or cls_first_ts < prev_start:
                    idle_window_start_by_class[cls_name] = cls_first_ts

    detected_unique_counts = deduplicate_equipment_across_cameras(
        eligible_frames_by_cam,
        reid_similarity_threshold=reid_similarity_threshold,
        ml_class_to_code=ml_class_to_code,
    )

    # Always reconcile motion counts so active + idle <= detected_unique for every class
    active_by_class: dict[str, int] = {}
    idle_by_class: dict[str, int] = {}
    moving_by_class: dict[str, int] = {}
    all_motion_classes = set(raw_active.keys()) | set(raw_idle.keys()) | set(raw_moving.keys())
    for cls_name in all_motion_classes:
        a_cnt = raw_active.get(cls_name, 0)
        i_cnt = raw_idle.get(cls_name, 0)
        m_cnt = raw_moving.get(cls_name, 0)
        unique_cnt = detected_unique_counts.get(cls_name, 0)

        if unique_cnt <= 0:
            a_cnt, i_cnt, m_cnt = 0, 0, 0
        else:
            if (a_cnt + i_cnt) > unique_cnt:
                capped_active = min(a_cnt, unique_cnt)
                capped_idle = min(i_cnt, unique_cnt - capped_active)
                a_cnt, i_cnt = capped_active, capped_idle
            m_cnt = min(m_cnt, unique_cnt)

        if a_cnt > 0:
            active_by_class[cls_name] = a_cnt
        if i_cnt > 0:
            idle_by_class[cls_name] = i_cnt
        if m_cnt > 0:
            moving_by_class[cls_name] = m_cnt

    # Domain rule: trucks waiting next to an active excavator are loading, not idle
    if active_by_class.get("excavator", 0) > 0:
        for truck_type in TRUCK_PAIR_CLASSES:
            idle_trucks = idle_by_class.pop(truck_type, 0)
            if idle_trucks > 0:
                active_by_class[truck_type] = active_by_class.get(truck_type, 0) + idle_trucks

    total_active = sum(active_by_class.values())
    total_idle = sum(idle_by_class.values())
    total_moving = sum(moving_by_class.values())
    total_unique = sum(detected_unique_counts.values())

    req_map = {
        normalize_class_name(code, ml_class_to_code): int(cnt)
        for code, cnt in required_equipment.items()
    }
    allowed_set = {
        normalize_class_name(item.split(":")[0], ml_class_to_code)
        for item in allowed_equipment
        if item
    }
    total_required = sum(req_map.values())

    missing_equipment: dict[str, dict[str, int]] = {}
    for req_type, req_cnt in req_map.items():
        actual_cnt = detected_unique_counts.get(req_type, 0)
        if actual_cnt < req_cnt:
            missing_equipment[req_type] = {
                "required": req_cnt,
                "actual": actual_cnt,
                "missing": req_cnt - actual_cnt,
            }

    unauthorized_equipment = sorted(
        det
        for det in detected_unique_counts
        if det != "unknown" and det not in req_map and det not in allowed_set
    )

    surplus_equipment: dict[str, int] = {}
    for req_type, req_cnt in req_map.items():
        actual_cnt = detected_unique_counts.get(req_type, 0)
        if actual_cnt > req_cnt + 2:
            surplus_equipment[req_type] = actual_cnt - req_cnt

    now_utc = ensure_utc(now)
    stage_start_utc = ensure_utc(stage_base_start)
    is_night_hours = (
        is_night_work_hours(
            now_utc,
            site_timezone=site_timezone,
            work_day_start_hour=work_day_start_hour,
            work_day_end_hour=work_day_end_hour,
        )
        if (enforce_work_hours and now_utc is not None)
        else False
    )
    is_work_before_stage_start = (
        stage_status == "PLANNED"
        and now_utc is not None
        and stage_start_utc is not None
        and now_utc < stage_start_utc
        and total_moving > 0
    )

    # Filter idle classes by flexible min_idle_duration_sec (supports both 30s showcase & 30m production)
    alertable_idle_by_class: dict[str, int] = {}
    for cls_name, cnt in idle_by_class.items():
        observed_sec = max(
            window_span_by_class.get(cls_name, 0.0),
            float((idle_duration_by_class or {}).get(cls_name, 0.0)),
        )
        if min_idle_duration_sec <= 0 or observed_sec >= float(min_idle_duration_sec):
            alertable_idle_by_class[cls_name] = cnt

    last_frame_id = eligible_frames[-1].frame_id if eligible_frames else None
    moving_frame_id = _find_latest_frame_for_cameras(eligible_frames, moving_camera_ids)
    candidate_violations: list[AlertTriggerRequest] = []

    if is_night_hours:
        # During night / non-working hours: no deficit or idle alerts, only RED alert for actually moving equipment
        if total_moving > 0:
            candidate_violations.append(
                AlertTriggerRequest(
                    project_id=project_id,
                    schedule_id=schedule_id,
                    severity="RED",
                    trigger_type="WORK_OFF_SCHEDULE",
                    trigger_frame_id=moving_frame_id,
                    details={
                        "message": (
                            f"Зафиксирована работа техники ({total_moving} ед.) "
                            f"в ночные/нерабочие часы "
                            f"({work_day_end_hour:02d}:00–{work_day_start_hour:02d}:00, {site_timezone})"
                        ),
                        "reason": "NIGHT_HOURS",
                        "active_equipment": moving_by_class,
                        "active_count": total_moving,
                        "work_day_start_hour": work_day_start_hour,
                        "work_day_end_hour": work_day_end_hour,
                        "site_timezone": site_timezone,
                    },
                )
            )
    elif stage_status == "PLANNED":
        # Before stage starts: never fire EQUIPMENT_DEFICIT, only RED alert if equipment is actively moving
        if is_work_before_stage_start and stage_start_utc is not None:
            candidate_violations.append(
                AlertTriggerRequest(
                    project_id=project_id,
                    schedule_id=schedule_id,
                    severity="RED",
                    trigger_type="WORK_OFF_SCHEDULE",
                    trigger_frame_id=moving_frame_id,
                    details={
                        "message": (
                            f"Обнаружена работа техники ({total_moving} ед.) "
                            f"до планового старта этапа "
                            f"(план: {stage_start_utc.strftime('%d.%m.%Y')})"
                        ),
                        "reason": "BEFORE_STAGE_START",
                        "active_equipment": moving_by_class,
                    },
                )
            )
    else:
        # Active stage (IN_PROGRESS / DELAYED) during working hours
        if missing_equipment and is_critical_path:
            missing_text = ", ".join(
                f"{t} (не хватает {info['missing']} шт.)"
                for t, info in missing_equipment.items()
            )
            candidate_violations.append(
                AlertTriggerRequest(
                    project_id=project_id,
                    schedule_id=schedule_id,
                    severity="RED",
                    trigger_type="EQUIPMENT_DEFICIT",
                    trigger_frame_id=last_frame_id,
                    escalation_hours=None,
                    details={
                        "message": f"Критический дефицит техники: {missing_text}",
                        "missing_equipment": missing_equipment,
                        "is_critical_path": True,
                    },
                )
            )
        elif missing_equipment:
            missing_text = ", ".join(
                f"{t} (не хватает {info['missing']} шт.)"
                for t, info in missing_equipment.items()
            )
            candidate_violations.append(
                AlertTriggerRequest(
                    project_id=project_id,
                    schedule_id=schedule_id,
                    severity="YELLOW",
                    trigger_type="EQUIPMENT_DEFICIT",
                    trigger_frame_id=last_frame_id,
                    escalation_hours=effective_deficit_hours,
                    details={
                        "message": f"Дефицит техники на этапе: {missing_text}",
                        "missing_equipment": missing_equipment,
                        "is_critical_path": False,
                    },
                )
            )

        if alertable_idle_by_class:
            idle_cam_ids: set[str] = set()
            for cls_name in alertable_idle_by_class:
                idle_cam_ids.update(idle_camera_ids_by_class.get(cls_name, set()))
            idle_frame_id = _find_latest_frame_for_cameras(eligible_frames, idle_cam_ids)
            alertable_total_idle = sum(alertable_idle_by_class.values())
            idle_list_str = ", ".join(
                f"{cls_name} ({cnt} шт.)"
                for cls_name, cnt in sorted(alertable_idle_by_class.items())
            )
            # Per ТЗ, idle of ONLY auxiliary (allowed_equipment, non-required) machines is "forever yellow"
            has_required_idle = any(cls_name in req_map for cls_name in alertable_idle_by_class)
            idle_escalation = effective_idle_hours if has_required_idle else None
            candidate_violations.append(
                AlertTriggerRequest(
                    project_id=project_id,
                    schedule_id=schedule_id,
                    severity="YELLOW",
                    trigger_type="EQUIPMENT_IDLE",
                    trigger_frame_id=idle_frame_id,
                    escalation_hours=idle_escalation,
                    details={
                        "message": f"Зафиксирован технологический простой техники: {idle_list_str}",
                        "idle_equipment": alertable_idle_by_class,
                        "total_idle_count": alertable_total_idle,
                    },
                )
            )

        if unauthorized_equipment:
            mismatch_frame_id = _find_latest_frame_with_classes(
                eligible_frames, set(unauthorized_equipment), ml_class_to_code
            )
            unauth_str = ", ".join(f"«{t}»" for t in unauthorized_equipment)
            candidate_violations.append(
                AlertTriggerRequest(
                    project_id=project_id,
                    schedule_id=schedule_id,
                    severity="YELLOW",
                    trigger_type="EQUIPMENT_MISMATCH",
                    trigger_frame_id=mismatch_frame_id,
                    escalation_hours=effective_mismatch_hours,
                    details={
                        "message": f"На объекте зафиксирована лишняя техника: {unauth_str}",
                        "unauthorized_types": unauthorized_equipment,
                    },
                )
            )

        if surplus_equipment:
            surplus_frame_id = _find_latest_frame_with_classes(
                eligible_frames, set(surplus_equipment.keys()), ml_class_to_code
            )
            surplus_str = ", ".join(
                f"{t} (+{cnt} шт.)" for t, cnt in surplus_equipment.items()
            )
            candidate_violations.append(
                AlertTriggerRequest(
                    project_id=project_id,
                    schedule_id=schedule_id,
                    severity="YELLOW",
                    trigger_type="EQUIPMENT_SURPLUS",
                    trigger_frame_id=surplus_frame_id,
                    escalation_hours=effective_surplus_hours,
                    details={
                        "message": f"Избыток техники сверх норматива: {surplus_str}",
                        "surplus_equipment": surplus_equipment,
                    },
                )
            )

    if any(v.severity == "RED" for v in candidate_violations):
        compliance_status = "VIOLATION"
    elif any(v.severity == "YELLOW" for v in candidate_violations):
        compliance_status = "WARNING"
    else:
        compliance_status = "NORMAL"

    equipment_summary = {
        "required": req_map,
        "allowed": sorted(allowed_set),
        "detected_unique": detected_unique_counts,
        "idle_breakdown": idle_by_class,
    }
    notes = f"Окно {len(frames)} кадров. Уникальных: {total_unique}, простой: {total_idle}"

    return ProjectWindowAnalysis(
        active_by_class=active_by_class,
        idle_by_class=idle_by_class,
        detected_unique_counts=detected_unique_counts,
        total_active=total_active,
        total_idle=total_idle,
        total_unique=total_unique,
        total_required=total_required,
        compliance_status=compliance_status,
        equipment_summary=equipment_summary,
        candidate_violations=candidate_violations,
        notes=notes,
        idle_window_start_by_class={
            cls_name: ts
            for cls_name, ts in idle_window_start_by_class.items()
            if cls_name in idle_by_class
        },
    )
