import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
import logging
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.utils import ensure_utc
from app.core.vision_analytics import (
    FrameSnapshot,
    ProjectWindowAnalysis,
    analyze_project_window,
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
) -> ProjectWindowAnalysis | None:
    """Analyze the latest frame window for one ACTIVE project, persist project-level
    interval analytics (`camera_id=None`), and sync alert violations."""
    alerts = alert_service or AlertService(session)
    schedules_svc = schedule_service or ScheduleService(session)
    monitoring = monitoring_service or MonitoringService(session)
    dict_svc = dictionary_service or DictionaryService(session)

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
        return None

    effective_settings = await dict_svc.get_effective_settings(project.id)
    lookback_cutoff = now - timedelta(minutes=effective_settings.idle_threshold_minutes)

    needed_limit = cfg.window_frames_count * max(len(project.cameras), 1)
    frames_stmt = (
        select(CameraFrameAnalysis)
        .where(
            CameraFrameAnalysis.project_id == project.id,
            CameraFrameAnalysis.processed_at.is_not(None),
            CameraFrameAnalysis.captured_at >= lookback_cutoff,
        )
        .order_by(desc(CameraFrameAnalysis.captured_at))
        .limit(needed_limit)
    )
    frames = list(reversed((await session.scalars(frames_stmt)).all()))
    if len(frames) < 2:
        return None

    # Require at least one camera with >= 2 frames so motion analysis does not emit bogus 0/0 on tick 1
    cam_counts = Counter(f.camera_id for f in frames)
    if not any(cnt >= 2 for cnt in cam_counts.values()):
        return None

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

    # sync_violations commits both the interval analytics record and alert mutations atomically
    await alerts.sync_violations(project.id, analysis.candidate_violations)
    return analysis


async def run_analytics_once(
    session: AsyncSession,
    cfg: WorkerRuntimeConfig,
    now: datetime | None = None,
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
            )
            if result is not None:
                processed += 1
        except Exception as exc:
            await session.rollback()
            logger.error("Ошибка аналитики проекта %s: %s", project_id, exc)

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
