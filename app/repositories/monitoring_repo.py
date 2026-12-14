import uuid
from datetime import datetime
from typing import Sequence
from sqlalchemy import Integer, String, cast, delete, desc, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Alert,
    Camera,
    CameraFrameAnalysis,
    CameraIntervalAnalytics,
    Project,
    SystemSetting,
    WorkerConfig,
)


class MonitoringRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_project_by_id(
        self, project_id: uuid.UUID, *, for_update: bool = False
    ) -> Project | None:
        if for_update:
            stmt = (
                select(Project)
                .where(Project.id == project_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            return await self._session.scalar(stmt)
        return await self._session.get(Project, project_id)

    async def get_camera_by_id(
        self, camera_id: uuid.UUID, *, for_update: bool = False
    ) -> Camera | None:
        if for_update:
            stmt = (
                select(Camera)
                .where(Camera.id == camera_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            return await self._session.scalar(stmt)
        return await self._session.get(Camera, camera_id)

    async def get_cameras_by_project_id(
        self, project_id: uuid.UUID, only_active: bool = False
    ) -> Sequence[Camera]:
        query = select(Camera).where(Camera.project_id == project_id)
        if only_active:
            query = query.where(Camera.is_active.is_(True))
        query = query.order_by(Camera.created_at.asc())
        return (await self._session.scalars(query)).all()

    async def get_active_camera_targets(
        self,
    ) -> list[tuple[uuid.UUID, uuid.UUID, str]]:
        """Return (project_id, camera_id, stream_url) for every active camera of every ACTIVE project."""
        stmt = (
            select(Camera.project_id, Camera.id, Camera.stream_url)
            .join(Project, Project.id == Camera.project_id)
            .where(Project.status == "ACTIVE", Camera.is_active.is_(True))
            .order_by(Camera.project_id.asc(), Camera.created_at.asc(), Camera.id.asc())
        )
        return [(row[0], row[1], row[2]) for row in (await self._session.execute(stmt)).all()]

    async def get_recent_window_frames(
        self,
        project_id: uuid.UUID,
        camera_ids: Sequence[uuid.UUID],
        *,
        since: datetime,
        per_camera_limit: int,
    ) -> list[CameraFrameAnalysis]:
        """Return up to `per_camera_limit` latest processed frames per active camera since `since`."""
        if not camera_ids or per_camera_limit <= 0:
            return []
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
                CameraFrameAnalysis.project_id == project_id,
                CameraFrameAnalysis.camera_id.in_(list(camera_ids)),
                CameraFrameAnalysis.processed_at.is_not(None),
                CameraFrameAnalysis.captured_at >= since,
            )
            .subquery()
        )
        stmt = (
            select(CameraFrameAnalysis)
            .join(ranked_subq, CameraFrameAnalysis.id == ranked_subq.c.frame_id)
            .where(ranked_subq.c.rn <= per_camera_limit)
            .order_by(
                CameraFrameAnalysis.captured_at.asc(),
                CameraFrameAnalysis.id.asc(),
            )
        )
        return list((await self._session.scalars(stmt)).all())

    async def get_frame_image_paths_by_camera_id(
        self, camera_id: uuid.UUID
    ) -> list[str]:
        stmt = select(CameraFrameAnalysis.image_path).where(
            CameraFrameAnalysis.camera_id == camera_id,
            CameraFrameAnalysis.image_path.is_not(None),
        )
        return [path for path in (await self._session.scalars(stmt)).all() if path]

    async def delete_camera(self, camera: Camera) -> None:
        await self._session.delete(camera)

    async def list_interval_analytics(
        self, project_id: uuid.UUID, limit: int = 50, offset: int = 0
    ) -> Sequence[CameraIntervalAnalytics]:
        query = (
            select(CameraIntervalAnalytics)
            .where(CameraIntervalAnalytics.project_id == project_id)
            .order_by(CameraIntervalAnalytics.interval_end.desc())
            .limit(limit)
            .offset(offset)
        )
        return (await self._session.scalars(query)).all()

    async def get_latest_frames_for_all_cameras(
        self, project_id: uuid.UUID
    ) -> Sequence[CameraFrameAnalysis]:
        """Возвращает последний просчитанный кадр по каждой камере объекта"""
        query = (
            select(CameraFrameAnalysis)
            .where(
                CameraFrameAnalysis.project_id == project_id,
                CameraFrameAnalysis.processed_at.is_not(None),
                CameraFrameAnalysis.detection_result.is_not(None),
            )
            .distinct(CameraFrameAnalysis.camera_id)
            .order_by(CameraFrameAnalysis.camera_id, CameraFrameAnalysis.captured_at.desc())
        )
        return (await self._session.scalars(query)).all()

    async def delete_frames_before(
        self, cutoff: datetime
    ) -> Sequence[str]:
        stmt = (
            delete(CameraFrameAnalysis)
            .where(
                CameraFrameAnalysis.captured_at < cutoff,
                CameraFrameAnalysis.is_saved_for_report.is_(False),
            )
            .returning(CameraFrameAnalysis.image_path)
        )
        result = await self._session.execute(stmt)
        return [row[0] for row in result.all() if row[0]]

    async def delete_expired_report_frames(
        self,
        now: datetime,
        default_retention_days: int,
    ) -> Sequence[str]:
        """Delete report-saved frames older than each project's SystemSetting.frame_retention_days
        (falling back to global/default retention_days)."""
        project_retention_subq = (
            select(SystemSetting.frame_retention_days)
            .where(SystemSetting.project_id == CameraFrameAnalysis.project_id)
            .correlate(CameraFrameAnalysis)
            .scalar_subquery()
        )
        effective_days = cast(
            func.coalesce(project_retention_subq, default_retention_days),
            Integer,
        )
        retention_interval = func.make_interval(0, 0, 0, effective_days)
        violation_frame_match = Alert.details["violations"].contains(
            func.jsonb_build_array(
                func.jsonb_build_object("frame_id", cast(CameraFrameAnalysis.id, String))
            )
        )
        referenced_by_open_alert = exists(
            select(1).where(
                Alert.project_id == CameraFrameAnalysis.project_id,
                Alert.status == "OPEN",
                or_(
                    Alert.trigger_frame_id == CameraFrameAnalysis.id,
                    violation_frame_match,
                ),
            )
        )
        stmt = (
            delete(CameraFrameAnalysis)
            .where(
                CameraFrameAnalysis.is_saved_for_report.is_(True),
                CameraFrameAnalysis.captured_at < (now - retention_interval),
                ~referenced_by_open_alert,
            )
            .returning(CameraFrameAnalysis.image_path)
        )
        result = await self._session.execute(stmt)
        return [row[0] for row in result.all() if row[0]]

    async def get_existing_frame_ids_for_project(
        self,
        project_id: uuid.UUID,
        frame_ids: Sequence[uuid.UUID],
    ) -> set[uuid.UUID]:
        if not frame_ids:
            return set()
        stmt = select(CameraFrameAnalysis.id).where(
            CameraFrameAnalysis.project_id == project_id,
            CameraFrameAnalysis.id.in_(list(frame_ids)),
        )
        return set((await self._session.scalars(stmt)).all())

    async def mark_frames_saved_for_report(
        self,
        project_id: uuid.UUID,
        frame_ids: Sequence[uuid.UUID],
    ) -> int:
        unique_ids = list(dict.fromkeys(frame_ids))
        if not unique_ids:
            return 0
        stmt = (
            update(CameraFrameAnalysis)
            .where(
                CameraFrameAnalysis.project_id == project_id,
                CameraFrameAnalysis.id.in_(unique_ids),
                CameraFrameAnalysis.is_saved_for_report.is_(False),
            )
            .values(is_saved_for_report=True)
        )
        result = await self._session.execute(stmt)
        return int(result.rowcount or 0)

    async def get_worker_config(self) -> WorkerConfig | None:
        return await self._session.get(WorkerConfig, 1)

    async def upsert_worker_config(
        self,
        *,
        capture_interval_sec: int,
        analytics_interval_sec: int,
        window_frames_count: int,
        idle_pixel_threshold: float,
        reid_similarity_threshold: float,
        frame_retention_minutes: int,
        min_idle_duration_sec: int,
    ) -> WorkerConfig:
        stmt = (
            pg_insert(WorkerConfig)
            .values(
                id=1,
                capture_interval_sec=capture_interval_sec,
                analytics_interval_sec=analytics_interval_sec,
                window_frames_count=window_frames_count,
                idle_pixel_threshold=idle_pixel_threshold,
                reid_similarity_threshold=reid_similarity_threshold,
                frame_retention_minutes=frame_retention_minutes,
                min_idle_duration_sec=min_idle_duration_sec,
            )
            .on_conflict_do_update(
                index_elements=[WorkerConfig.id],
                set_={
                    "capture_interval_sec": capture_interval_sec,
                    "analytics_interval_sec": analytics_interval_sec,
                    "window_frames_count": window_frames_count,
                    "idle_pixel_threshold": idle_pixel_threshold,
                    "reid_similarity_threshold": reid_similarity_threshold,
                    "frame_retention_minutes": frame_retention_minutes,
                    "min_idle_duration_sec": min_idle_duration_sec,
                    "updated_at": func.now(),
                },
            )
            .returning(WorkerConfig)
        )
        result = await self._session.execute(
            stmt,
            execution_options={"populate_existing": True},
        )
        return result.scalar_one()

    def add(self, entity) -> None:
        self._session.add(entity)
