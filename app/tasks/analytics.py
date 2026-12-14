import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
import logging
import uuid
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.utils import ensure_utc
from app.core.vision_analytics import (
    FrameSnapshot,
    ProjectWindowAnalysis,
    analyze_project_window,
    is_night_work_hours,
)
from app.db.models import (
    CameraFrameAnalysis,
    Project,
)
from app.db.session import AsyncSessionLocal
from app.schemas.monitoring import WorkerRuntimeConfig
from app.services.alert_service import AlertService
from app.services.dictionary_service import DictionaryService
from app.services.monitoring_service import MonitoringService
from app.services.schedule_service import ScheduleService

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] [ANALYTICS] %(message)s")
logger = logging.getLogger("analytics")


class IdleDurationTracker:
    """Tracks continuous per-(project, equipment_class) idle duration across analytics ticks
    so long production idle thresholds (e.g. 30m) work even when raw JPEGs rotate every 5m."""

    def __init__(self) -> None:
        # (project_id, cls_name) -> (idle_started_at, last_seen_at)
        self._state: dict[tuple[uuid.UUID, str], tuple[datetime, datetime]] = {}

    def get_durations(
        self,
        project_id: uuid.UUID,
        now: datetime,
        *,
        max_gap_sec: float,
    ) -> dict[str, float]:
        durations: dict[str, float] = {}
        stale_keys: list[tuple[uuid.UUID, str]] = []
        for (pid, cls_name), (started_at, last_seen_at) in self._state.items():
            if pid != project_id:
                continue
            gap = (now - last_seen_at).total_seconds()
            if gap < 0 or gap > max_gap_sec:
                stale_keys.append((pid, cls_name))
                continue
            durations[cls_name] = max((now - started_at).total_seconds(), 0.0)
        for key in stale_keys:
            self._state.pop(key, None)
        return durations

    def update(
        self,
        project_id: uuid.UUID,
        idle_by_class: dict[str, int],
        *,
        window_start_by_class: dict[str, datetime] | None = None,
        now: datetime,
    ) -> None:
        active_idle_classes = {cls_name for cls_name, cnt in idle_by_class.items() if cnt > 0}
        to_remove = [
            key
            for key in self._state
            if key[0] == project_id and key[1] not in active_idle_classes
        ]
        for key in to_remove:
            self._state.pop(key, None)

        starts = window_start_by_class or {}
        for cls_name in active_idle_classes:
            cls_start = min(starts.get(cls_name, now), now)
            key = (project_id, cls_name)
            prev = self._state.get(key)
            if prev is None:
                self._state[key] = (cls_start, now)
            else:
                self._state[key] = (min(prev[0], cls_start), now)

    def clear(self, project_id: uuid.UUID | None = None) -> None:
        if project_id is None:
            self._state.clear()
        else:
            for key in [k for k in self._state if k[0] == project_id]:
                self._state.pop(key, None)

    def retain_projects(self, active_project_ids: set[uuid.UUID]) -> None:
        """Evict tracked idle state for projects that are no longer ACTIVE."""
        for key in [k for k in self._state if k[0] not in active_project_ids]:
            self._state.pop(key, None)


_default_idle_tracker = IdleDurationTracker()


async def process_project_analytics(
    session: AsyncSession,
    project: Project,
    cfg: WorkerRuntimeConfig,
    ml_class_to_code: dict[str, str],
    now: datetime,
    *,
    alert_service: AlertService | None = None,
    schedule_service: ScheduleService | None = None,
    monitoring_service: MonitoringService | None = None,
    dictionary_service: DictionaryService | None = None,
    idle_tracker: IdleDurationTracker | None = None,
) -> ProjectWindowAnalysis | None:
    """Analyze the latest frame window for one ACTIVE project, persist project-level
    interval analytics (`camera_id=None`), and sync alert violations."""
    now = ensure_utc(now) or datetime.now(timezone.utc)
    alerts = alert_service or AlertService(session)
    schedules_svc = schedule_service or ScheduleService(session)
    monitoring = monitoring_service or MonitoringService(session)
    dict_svc = dictionary_service or DictionaryService(session)
    tracker = idle_tracker if idle_tracker is not None else _default_idle_tracker

    # Always use the freshly synced schedules returned by ScheduleService
    schedules_sorted = await schedules_svc.sync_stage_statuses(project.id, now=now)
    current_stage = next(
        (s for s in schedules_sorted if s.status in ("IN_PROGRESS", "DELAYED")),
        None,
    )
    if not current_stage:
        current_stage = next(
            (s for s in schedules_sorted if s.status == "PLANNED"),
            None,
        )
    if not current_stage:
        tracker.clear(project.id)
        return None

    active_cam_ids = [cam.id for cam in project.cameras if cam.is_active]
    if not active_cam_ids:
        tracker.clear(project.id)
        return None

    effective_settings = await dict_svc.get_effective_settings(project.id)
    lookback_cutoff = now - timedelta(minutes=effective_settings.idle_threshold_minutes)

    ranked_subq = (
        select(
            CameraFrameAnalysis.id.label("frame_id"),
            func.row_number()
            .over(
                partition_by=CameraFrameAnalysis.camera_id,
                order_by=(
                    desc(CameraFrameAnalysis.captured_at),
                    desc(CameraFrameAnalysis.id),
                ),
            )
            .label("rn"),
        )
        .where(
            CameraFrameAnalysis.project_id == project.id,
            CameraFrameAnalysis.camera_id.in_(active_cam_ids),
            CameraFrameAnalysis.processed_at.is_not(None),
            CameraFrameAnalysis.captured_at >= lookback_cutoff,
        )
        .subquery()
    )
    frames_stmt = (
        select(CameraFrameAnalysis)
        .join(ranked_subq, CameraFrameAnalysis.id == ranked_subq.c.frame_id)
        .where(ranked_subq.c.rn <= cfg.window_frames_count)
        .order_by(
            CameraFrameAnalysis.captured_at.asc(),
            CameraFrameAnalysis.id.asc(),
        )
    )
    frames = list((await session.scalars(frames_stmt)).all())
    if len(frames) < 2:
        tracker.clear(project.id)
        return None

    # Require at least one active camera with >= 2 frames and drop single-frame cameras so
    # an offline or newly-booted 1-frame camera cannot skew interval_start/interval_end/latest_frame_ts.
    cam_counts = Counter(f.camera_id for f in frames)
    eligible_cam_ids = {cid for cid, cnt in cam_counts.items() if cnt >= 2}
    if not eligible_cam_ids:
        tracker.clear(project.id)
        return None
    frames = [f for f in frames if f.camera_id in eligible_cam_ids]

    snapshots = [
        FrameSnapshot(
            frame_id=f.id,
            camera_id=str(f.camera_id),
            captured_at=f.captured_at,
            detections=f.detection_result if isinstance(f.detection_result, list) else [],
            embeddings=f.embeddings_data if isinstance(f.embeddings_data, list) else [],
        )
        for f in frames
    ]

    req_map = {
        r.equipment_type: r.required_count
        for r in current_stage.equipment_requirements
    }

    # Measure idle duration against the latest captured frame timestamp (not wall-clock `now`)
    # so an offline camera whose frames stopped arriving can never trigger false EQUIPMENT_IDLE.
    latest_frame_ts = ensure_utc(frames[-1].captured_at) or now
    max_gap_sec = float(max(cfg.analytics_interval_sec * 10, 120))
    idle_durations = tracker.get_durations(
        project.id, latest_frame_ts, max_gap_sec=max_gap_sec
    )

    analysis = analyze_project_window(
        project_id=project.id,
        schedule_id=current_stage.id,
        stage_status=current_stage.status,
        stage_base_start=current_stage.base_start_date,
        is_critical_path=bool(current_stage.is_critical_path),
        required_equipment=req_map,
        allowed_equipment=current_stage.allowed_equipment or [],
        frames=snapshots,
        now=now,
        idle_pixel_threshold=cfg.idle_pixel_threshold,
        reid_similarity_threshold=cfg.reid_similarity_threshold,
        ml_class_to_code=ml_class_to_code,
        yellow_to_red_timeout_hours=effective_settings.yellow_to_red_timeout_hours,
        min_idle_duration_sec=cfg.min_idle_duration_sec,
        idle_duration_by_class=idle_durations,
        work_day_start_hour=effective_settings.work_day_start_hour,
        work_day_end_hour=effective_settings.work_day_end_hour,
        site_timezone=effective_settings.site_timezone,
        enforce_work_hours=True,
    )

    await monitoring.record_project_interval_analytics(
        project_id=project.id,
        schedule_id=current_stage.id,
        interval_start=frames[0].captured_at,
        interval_end=frames[-1].captured_at,
        active_equipment_count=analysis.total_active,
        idle_equipment_count=analysis.total_idle,
        required_equipment_count=analysis.total_required,
        equipment_summary=analysis.equipment_summary,
        compliance_status=analysis.compliance_status,
        notes=analysis.notes,
        commit=False,
    )

    night_now = is_night_work_hours(
        now,
        site_timezone=effective_settings.site_timezone,
        work_day_start_hour=effective_settings.work_day_start_hour,
        work_day_end_hour=effective_settings.work_day_end_hour,
    )

    # sync_violations commits both the interval analytics record and alert mutations atomically;
    # during night hours preserve existing daytime YELLOW alerts so multi-day escalation timers survive overnight
    await alerts.sync_violations(
        project.id,
        analysis.candidate_violations,
        preserve_existing_yellow=night_now,
    )

    tracker.update(
        project.id,
        {} if (night_now or current_stage.status == "PLANNED") else analysis.idle_by_class,
        window_start_by_class=analysis.idle_window_start_by_class,
        now=latest_frame_ts,
    )
    return analysis


async def run_analytics_once(
    session: AsyncSession,
    cfg: WorkerRuntimeConfig,
    now: datetime | None = None,
    *,
    idle_tracker: IdleDurationTracker | None = None,
) -> int:
    """Process one analytics tick across all ACTIVE projects with per-project error isolation."""
    tick_now = ensure_utc(now) or datetime.now(timezone.utc)
    alert_service = AlertService(session)
    schedule_service = ScheduleService(session)
    monitoring_service = MonitoringService(session)
    dictionary_service = DictionaryService(session)
    ml_class_to_code = await monitoring_service.get_ml_class_to_code_map()

    # Load plain UUIDs up front so per-project rollback never expires an iterated ORM list
    project_ids = list(
        (
            await session.scalars(
                select(Project.id)
                .where(Project.status == "ACTIVE")
                .order_by(Project.id.asc())
            )
        ).all()
    )

    processed = 0
    for project_id in project_ids:
        try:
            project = await session.scalar(
                select(Project)
                .where(Project.id == project_id, Project.status == "ACTIVE")
                .options(selectinload(Project.cameras))
            )
            if project is None:
                continue

            result = await process_project_analytics(
                session,
                project,
                cfg,
                ml_class_to_code,
                tick_now,
                alert_service=alert_service,
                schedule_service=schedule_service,
                monitoring_service=monitoring_service,
                dictionary_service=dictionary_service,
                idle_tracker=idle_tracker,
            )
            if result is not None:
                processed += 1
        except Exception as exc:
            await session.rollback()
            logger.error("Ошибка аналитики проекта %s: %s", project_id, exc)

    tracker_to_prune = idle_tracker if idle_tracker is not None else _default_idle_tracker
    tracker_to_prune.retain_projects(set(project_ids))
    return processed


async def run_analytics_task():
    logger.info("Analytics worker запущен")

    while True:
        cfg = WorkerRuntimeConfig()

        try:
            async with AsyncSessionLocal() as session:
                cfg = await MonitoringService(session).get_worker_config()
                processed = await run_analytics_once(session, cfg)
                logger.info("Матрица окна обсчитана (проектов: %d)", processed)
        except Exception as e:
            logger.error("Ошибка в analytics task: %s", e)

        await asyncio.sleep(cfg.analytics_interval_sec)


if __name__ == "__main__":
    asyncio.run(run_analytics_task())
