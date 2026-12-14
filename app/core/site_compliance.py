from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.utils import ensure_utc
from app.core.vision_tracking import (
    TRUCK_PAIR_CLASSES,
    FrameSnapshot,
    analyze_camera_motion,
    deduplicate_equipment_across_cameras,
    normalize_class_name,
)


@dataclass(slots=True, frozen=True)
class ViolationCandidate:
    """Pure domain DTO emitted by site compliance evaluation (decoupled from API Pydantic schemas)."""

    project_id: uuid.UUID
    severity: Literal["YELLOW", "RED"]
    trigger_type: str
    schedule_id: uuid.UUID | None = None
    trigger_frame_id: uuid.UUID | None = None
    escalation_hours: int | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True, frozen=True)
class ComplianceConfig:
    """Thresholds and working-hours policy for a single project-window evaluation."""

    idle_pixel_threshold: float = 15.0
    reid_similarity_threshold: float = 0.78
    yellow_to_red_timeout_hours: int | None = None
    deficit_escalation_hours: int = 12
    idle_escalation_hours: int = 24
    mismatch_escalation_hours: int = 8
    min_idle_duration_sec: int = 0
    work_day_start_hour: int = 7
    work_day_end_hour: int = 22
    site_timezone: str = "Europe/Moscow"
    enforce_work_hours: bool = True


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
    candidate_violations: list[ViolationCandidate]
    notes: str
    idle_window_start_by_class: dict[str, datetime] = field(default_factory=dict)


@dataclass(slots=True)
class _AggregatedMotion:
    raw_active: dict[str, int]
    raw_idle: dict[str, int]
    raw_moving: dict[str, int]
    moving_camera_ids: set[str]
    idle_camera_ids_by_class: dict[str, set[str]]
    window_span_by_class: dict[str, float]
    idle_window_start_by_class: dict[str, datetime]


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


def _aggregate_camera_motion(
    eligible_frames_by_cam: Mapping[str, Sequence[FrameSnapshot]],
    *,
    idle_pixel_threshold: float,
    ml_class_to_code: Mapping[str, str] | None,
) -> _AggregatedMotion:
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

    return _AggregatedMotion(
        raw_active=raw_active,
        raw_idle=raw_idle,
        raw_moving=raw_moving,
        moving_camera_ids=moving_camera_ids,
        idle_camera_ids_by_class=idle_camera_ids_by_class,
        window_span_by_class=window_span_by_class,
        idle_window_start_by_class=idle_window_start_by_class,
    )


def _reconcile_motion_counts(
    aggregated: _AggregatedMotion,
    detected_unique_counts: Mapping[str, int],
) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
    """Cap per-class motion counts so active + idle <= detected_unique and pair trucks with active excavators."""
    active_by_class: dict[str, int] = {}
    idle_by_class: dict[str, int] = {}
    moving_by_class: dict[str, int] = {}

    all_motion_classes = (
        set(aggregated.raw_active.keys())
        | set(aggregated.raw_idle.keys())
        | set(aggregated.raw_moving.keys())
    )
    for cls_name in all_motion_classes:
        a_cnt = aggregated.raw_active.get(cls_name, 0)
        i_cnt = aggregated.raw_idle.get(cls_name, 0)
        m_cnt = aggregated.raw_moving.get(cls_name, 0)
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

    return active_by_class, idle_by_class, moving_by_class


def _evaluate_active_stage_violations(
    *,
    project_id: uuid.UUID,
    schedule_id: uuid.UUID,
    is_critical_path: bool,
    req_map: Mapping[str, int],
    missing_equipment: Mapping[str, dict[str, int]],
    alertable_idle_by_class: Mapping[str, int],
    unauthorized_equipment: Sequence[str],
    surplus_equipment: Mapping[str, int],
    eligible_frames: Sequence[FrameSnapshot],
    idle_camera_ids_by_class: Mapping[str, set[str]],
    last_frame_id: uuid.UUID | None,
    ml_class_to_code: Mapping[str, str] | None,
    cfg: ComplianceConfig,
) -> list[ViolationCandidate]:
    effective_deficit_hours = (
        cfg.yellow_to_red_timeout_hours
        if cfg.yellow_to_red_timeout_hours is not None
        else cfg.deficit_escalation_hours
    )
    effective_idle_hours = (
        cfg.yellow_to_red_timeout_hours
        if cfg.yellow_to_red_timeout_hours is not None
        else cfg.idle_escalation_hours
    )
    effective_mismatch_hours = (
        cfg.yellow_to_red_timeout_hours
        if cfg.yellow_to_red_timeout_hours is not None
        else cfg.mismatch_escalation_hours
    )
    # Per ТЗ, EQUIPMENT_SURPLUS is "forever yellow" (never auto-escalates to RED)
    effective_surplus_hours: int | None = None

    violations: list[ViolationCandidate] = []

    if missing_equipment and is_critical_path:
        missing_text = ", ".join(
            f"{t} (не хватает {info['missing']} шт.)"
            for t, info in missing_equipment.items()
        )
        violations.append(
            ViolationCandidate(
                project_id=project_id,
                schedule_id=schedule_id,
                severity="RED",
                trigger_type="EQUIPMENT_DEFICIT",
                trigger_frame_id=last_frame_id,
                escalation_hours=None,
                details={
                    "message": f"Критический дефицит техники: {missing_text}",
                    "missing_equipment": dict(missing_equipment),
                    "is_critical_path": True,
                },
            )
        )
    elif missing_equipment:
        missing_text = ", ".join(
            f"{t} (не хватает {info['missing']} шт.)"
            for t, info in missing_equipment.items()
        )
        violations.append(
            ViolationCandidate(
                project_id=project_id,
                schedule_id=schedule_id,
                severity="YELLOW",
                trigger_type="EQUIPMENT_DEFICIT",
                trigger_frame_id=last_frame_id,
                escalation_hours=effective_deficit_hours,
                details={
                    "message": f"Дефицит техники на этапе: {missing_text}",
                    "missing_equipment": dict(missing_equipment),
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
        violations.append(
            ViolationCandidate(
                project_id=project_id,
                schedule_id=schedule_id,
                severity="YELLOW",
                trigger_type="EQUIPMENT_IDLE",
                trigger_frame_id=idle_frame_id,
                escalation_hours=idle_escalation,
                details={
                    "message": f"Зафиксирован технологический простой техники: {idle_list_str}",
                    "idle_equipment": dict(alertable_idle_by_class),
                    "total_idle_count": alertable_total_idle,
                },
            )
        )

    if unauthorized_equipment:
        mismatch_frame_id = _find_latest_frame_with_classes(
            eligible_frames, set(unauthorized_equipment), ml_class_to_code
        )
        unauth_str = ", ".join(f"«{t}»" for t in unauthorized_equipment)
        violations.append(
            ViolationCandidate(
                project_id=project_id,
                schedule_id=schedule_id,
                severity="YELLOW",
                trigger_type="EQUIPMENT_MISMATCH",
                trigger_frame_id=mismatch_frame_id,
                escalation_hours=effective_mismatch_hours,
                details={
                    "message": f"На объекте зафиксирована лишняя техника: {unauth_str}",
                    "unauthorized_types": list(unauthorized_equipment),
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
        violations.append(
            ViolationCandidate(
                project_id=project_id,
                schedule_id=schedule_id,
                severity="YELLOW",
                trigger_type="EQUIPMENT_SURPLUS",
                trigger_frame_id=surplus_frame_id,
                escalation_hours=effective_surplus_hours,
                details={
                    "message": f"Избыток техники сверх норматива: {surplus_str}",
                    "surplus_equipment": dict(surplus_equipment),
                },
            )
        )

    return violations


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
    ml_class_to_code: Mapping[str, str] | None = None,
    idle_duration_by_class: Mapping[str, float] | None = None,
    config: ComplianceConfig | None = None,
) -> ProjectWindowAnalysis:
    """Pure functional evaluation of a project's frame window -> equipment counts & alert candidates."""
    cfg = config or ComplianceConfig()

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

    aggregated = _aggregate_camera_motion(
        eligible_frames_by_cam,
        idle_pixel_threshold=cfg.idle_pixel_threshold,
        ml_class_to_code=ml_class_to_code,
    )
    detected_unique_counts = deduplicate_equipment_across_cameras(
        eligible_frames_by_cam,
        reid_similarity_threshold=cfg.reid_similarity_threshold,
        ml_class_to_code=ml_class_to_code,
    )
    active_by_class, idle_by_class, moving_by_class = _reconcile_motion_counts(
        aggregated, detected_unique_counts
    )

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
            site_timezone=cfg.site_timezone,
            work_day_start_hour=cfg.work_day_start_hour,
            work_day_end_hour=cfg.work_day_end_hour,
        )
        if (cfg.enforce_work_hours and now_utc is not None)
        else False
    )
    is_work_before_stage_start = (
        stage_status == "PLANNED"
        and now_utc is not None
        and stage_start_utc is not None
        and now_utc < stage_start_utc
        and total_moving > 0
    )

    alertable_idle_by_class: dict[str, int] = {}
    for cls_name, cnt in idle_by_class.items():
        observed_sec = max(
            aggregated.window_span_by_class.get(cls_name, 0.0),
            float((idle_duration_by_class or {}).get(cls_name, 0.0)),
        )
        if cfg.min_idle_duration_sec <= 0 or observed_sec >= float(cfg.min_idle_duration_sec):
            alertable_idle_by_class[cls_name] = cnt

    last_frame_id = eligible_frames[-1].frame_id if eligible_frames else None
    moving_frame_id = _find_latest_frame_for_cameras(
        eligible_frames, aggregated.moving_camera_ids
    )
    candidate_violations: list[ViolationCandidate] = []

    if is_night_hours:
        if total_moving > 0:
            candidate_violations.append(
                ViolationCandidate(
                    project_id=project_id,
                    schedule_id=schedule_id,
                    severity="RED",
                    trigger_type="WORK_OFF_SCHEDULE",
                    trigger_frame_id=moving_frame_id,
                    details={
                        "message": (
                            f"Зафиксирована работа техники ({total_moving} ед.) "
                            f"в ночные/нерабочие часы "
                            f"({cfg.work_day_end_hour:02d}:00–{cfg.work_day_start_hour:02d}:00, {cfg.site_timezone})"
                        ),
                        "reason": "NIGHT_HOURS",
                        "active_equipment": moving_by_class,
                        "active_count": total_moving,
                        "work_day_start_hour": cfg.work_day_start_hour,
                        "work_day_end_hour": cfg.work_day_end_hour,
                        "site_timezone": cfg.site_timezone,
                    },
                )
            )
    elif stage_status == "PLANNED":
        if is_work_before_stage_start and stage_start_utc is not None:
            candidate_violations.append(
                ViolationCandidate(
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
        candidate_violations = _evaluate_active_stage_violations(
            project_id=project_id,
            schedule_id=schedule_id,
            is_critical_path=is_critical_path,
            req_map=req_map,
            missing_equipment=missing_equipment,
            alertable_idle_by_class=alertable_idle_by_class,
            unauthorized_equipment=unauthorized_equipment,
            surplus_equipment=surplus_equipment,
            eligible_frames=eligible_frames,
            idle_camera_ids_by_class=aggregated.idle_camera_ids_by_class,
            last_frame_id=last_frame_id,
            ml_class_to_code=ml_class_to_code,
            cfg=cfg,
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
            for cls_name, ts in aggregated.idle_window_start_by_class.items()
            if cls_name in idle_by_class
        },
    )
