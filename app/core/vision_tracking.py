from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
import math
from typing import Any
import uuid

STATIC_EQUIPMENT_CLASSES: frozenset[str] = frozenset({
    "mobile_crane",
    "tower_crane",
    "concrete_pump",
})
TRUCK_PAIR_CLASSES: tuple[str, ...] = ("dump_truck", "truck")
ASPECT_RATIO_IDLE_TOLERANCE: float = 0.05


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
            max_assoc_dist = max(
                idle_pixel_threshold * 5.0,
                2.0 * max(track.origin_w, track.origin_h),
            )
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
        motion_threshold = max(
            float(idle_pixel_threshold),
            0.04 * min(track.origin_w, track.origin_h),
        )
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
