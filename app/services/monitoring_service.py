import asyncio
from datetime import datetime, timedelta, timezone
import logging
import os
from typing import Any
import uuid
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DomainException, EntityNotFoundException, ProjectNotFoundException
from app.core.imaging import image_file_to_base64, render_annotated_frame
from app.core.permissions import has_project_access
from app.core.url_safety import UnsafeStreamURLError, validate_camera_stream_url
from app.core.utils import ensure_utc
from app.db.models import Camera, CameraFrameAnalysis, CameraIntervalAnalytics, User
from app.repositories.dictionary_repo import DictionaryRepository
from app.repositories.monitoring_repo import MonitoringRepository
from app.repositories.project_repo import ProjectRepository
from app.schemas.monitoring import (
    CameraCreate,
    CameraUpdate,
    DetectionItem,
    EmbeddingItem,
    WorkerRuntimeConfig,
)
from app.services.dictionary_service import DEFAULT_FRAME_RETENTION_DAYS

logger = logging.getLogger("monitoring_service")


def _render_snapshot_sync(
    image_path: str,
    detections: list[dict[str, Any]],
    class_name_map: dict[str, str],
) -> tuple[str | None, str | None, list[str]]:
    if not image_path or not os.path.exists(image_path):
        return None, None, []
    try:
        raw_b64 = image_file_to_base64(image_path)
        annotated_b64, classes_ru = render_annotated_frame(
            image_path, detections, class_name_map
        )
        return raw_b64, annotated_b64, classes_ru
    except Exception as exc:
        logger.warning("Failed to render snapshot for %s: %s", image_path, exc)
        return None, None, []


def _delete_files_sync(paths: list[str]) -> tuple[int, int]:
    deleted_files = 0
    missing_files = 0
    for path in paths:
        try:
            os.remove(path)
            deleted_files += 1
        except FileNotFoundError:
            missing_files += 1
        except OSError as exc:
            logger.warning("Failed to remove frame file %s: %s", path, exc)
    return deleted_files, missing_files


class MonitoringService:
    def __init__(
        self,
        session: AsyncSession,
        monitoring_repo: MonitoringRepository | None = None,
        project_repo: ProjectRepository | None = None,
        dict_repo: DictionaryRepository | None = None,
    ) -> None:
        self._session = session
        self._repo = monitoring_repo or MonitoringRepository(session)
        self._project_repo = project_repo or ProjectRepository(session)
        self._dict_repo = dict_repo or DictionaryRepository(session)

    async def _check_camera_permission(self, camera: Camera, user: User) -> None:
        if "admin" in user.roles:
            return
        project = await self._project_repo.get_by_id(camera.project_id)
        assignment = await self._project_repo.get_assignment(camera.project_id, user.id)
        if not has_project_access(
            user.roles,
            is_creator=bool(project and project.creator_id == user.id),
            assignment_role=assignment.role_in_project if assignment else None,
            allowed_project_roles=("foreman", "engineer"),
        ):
            raise DomainException(
                message="Недостаточно прав. Вы должны быть назначены прорабом или инженером на данный объект строительства",
                status_code=403,
            )

    @staticmethod
    def _validate_stream_url(stream_url: str) -> str:
        try:
            return validate_camera_stream_url(stream_url, resolve_dns=False)
        except UnsafeStreamURLError as exc:
            raise DomainException(message=str(exc), status_code=400) from exc

    async def create_camera(self, project_id: uuid.UUID, data: CameraCreate) -> Camera:
        project = await self._repo.get_project_by_id(project_id)
        if not project:
            raise ProjectNotFoundException(project_id)

        safe_url = self._validate_stream_url(data.stream_url)
        camera = Camera(
            project_id=project_id,
            stream_url=safe_url,
            is_active=True,
        )
        self._repo.add(camera)
        await self._session.commit()
        return camera

    async def list_cameras(self, project_id: uuid.UUID) -> list[Camera]:
        await self._ensure_project_exists(project_id)
        return list(await self._repo.get_cameras_by_project_id(project_id))

    async def update_camera(
        self, camera_id: uuid.UUID, data: CameraUpdate, current_user: User
    ) -> Camera:
        camera = await self._repo.get_camera_by_id(camera_id)
        if not camera:
            raise EntityNotFoundException(f"Камера {camera_id} не найдена")

        await self._check_camera_permission(camera, current_user)

        if data.stream_url is not None:
            camera.stream_url = self._validate_stream_url(data.stream_url)
        if data.is_active is not None:
            camera.is_active = data.is_active

        await self._session.commit()
        return camera

    async def delete_camera(self, camera_id: uuid.UUID, current_user: User) -> None:
        initial = await self._repo.get_camera_by_id(camera_id)
        if not initial:
            raise EntityNotFoundException(f"Камера {camera_id} не найдена")

        await self._check_camera_permission(initial, current_user)

        # Lock Project -> Camera to serialize with vision inserts and alert mutations
        await self._repo.get_project_by_id(initial.project_id, for_update=True)
        camera = await self._repo.get_camera_by_id(camera_id, for_update=True)
        if not camera:
            raise EntityNotFoundException(f"Камера {camera_id} не найдена")

        frame_paths = await self._repo.get_frame_image_paths_by_camera_id(camera.id)
        await self._repo.delete_camera(camera)
        await self._session.commit()

        if frame_paths:
            await asyncio.to_thread(_delete_files_sync, frame_paths)

    async def record_frame_analysis(
        self,
        *,
        camera_id: uuid.UUID,
        project_id: uuid.UUID,
        captured_at: datetime,
        image_path: str,
        detections: list[dict[str, Any]],
        embeddings: list[dict[str, Any]],
        commit: bool = True,
    ) -> CameraFrameAnalysis:
        validated_dets = [
            DetectionItem.model_validate(d).model_dump(by_alias=True)
            for d in detections
        ]
        validated_embs = [
            EmbeddingItem.model_validate(e).model_dump()
            for e in embeddings
        ]
        frame = CameraFrameAnalysis(
            camera_id=camera_id,
            project_id=project_id,
            captured_at=captured_at,
            image_path=image_path,
            detection_result=validated_dets,
            embeddings_data=validated_embs,
            processed_at=captured_at,
            is_saved_for_report=False,
        )
        self._repo.add(frame)
        if commit:
            await self._session.commit()
        return frame

    async def record_project_interval_analytics(
        self,
        *,
        project_id: uuid.UUID,
        schedule_id: uuid.UUID | None,
        interval_start: datetime,
        interval_end: datetime,
        active_equipment_count: int,
        idle_equipment_count: int,
        required_equipment_count: int,
        equipment_summary: dict[str, Any],
        compliance_status: str,
        notes: str | None = None,
        commit: bool = True,
    ) -> CameraIntervalAnalytics:
        record = CameraIntervalAnalytics(
            project_id=project_id,
            schedule_id=schedule_id,
            camera_id=None,
            interval_start=interval_start,
            interval_end=interval_end,
            active_equipment_count=active_equipment_count,
            idle_equipment_count=idle_equipment_count,
            required_equipment_count=required_equipment_count,
            equipment_summary=equipment_summary,
            compliance_status=compliance_status,
            notes=notes,
        )
        self._repo.add(record)
        if commit:
            await self._session.commit()
        return record

    async def get_worker_config(self) -> WorkerRuntimeConfig:
        row = await self._repo.get_worker_config()
        if row is None:
            return WorkerRuntimeConfig()
        return WorkerRuntimeConfig.model_validate(row)

    async def update_worker_config(
        self, data: WorkerRuntimeConfig
    ) -> WorkerRuntimeConfig:
        row = await self._repo.upsert_worker_config(
            capture_interval_sec=data.capture_interval_sec,
            analytics_interval_sec=data.analytics_interval_sec,
            window_frames_count=data.window_frames_count,
            idle_pixel_threshold=data.idle_pixel_threshold,
            reid_similarity_threshold=data.reid_similarity_threshold,
            frame_retention_minutes=data.frame_retention_minutes,
            min_idle_duration_sec=data.min_idle_duration_sec,
        )
        await self._session.commit()
        return WorkerRuntimeConfig.model_validate(row)

    async def cleanup_old_frames(
        self,
        retention_minutes: int,
        *,
        now: datetime | None = None,
    ) -> dict:
        current_time = ensure_utc(now) or datetime.now(timezone.utc)
        cutoff = current_time - timedelta(minutes=retention_minutes)

        paths = list(await self._repo.delete_frames_before(cutoff))
        await self._session.commit()

        deleted_files, missing_files = await asyncio.to_thread(_delete_files_sync, paths)

        return {
            "retention_minutes": retention_minutes,
            "cutoff": cutoff.isoformat(),
            "db_records_deleted": len(paths),
            "files_deleted": deleted_files,
            "files_missing": missing_files,
        }

    async def cleanup_frames_by_policy(
        self,
        *,
        now: datetime | None = None,
    ) -> dict:
        """Delete transient frames older than WorkerConfig.frame_retention_minutes
        and report-saved frames older than per-project/global SystemSetting.frame_retention_days."""
        current_time = ensure_utc(now) or datetime.now(timezone.utc)
        worker_cfg = await self.get_worker_config()
        global_settings = await self._dict_repo.get_global_settings()
        default_retention_days = (
            global_settings.frame_retention_days
            if global_settings is not None
            else DEFAULT_FRAME_RETENTION_DAYS
        )

        transient_cutoff = current_time - timedelta(
            minutes=worker_cfg.frame_retention_minutes
        )
        transient_paths = list(await self._repo.delete_frames_before(transient_cutoff))
        report_paths = list(
            await self._repo.delete_expired_report_frames(
                now=current_time,
                default_retention_days=default_retention_days,
            )
        )
        await self._session.commit()

        all_paths = transient_paths + report_paths
        deleted_files, missing_files = await asyncio.to_thread(
            _delete_files_sync, all_paths
        )

        return {
            "retention_minutes": worker_cfg.frame_retention_minutes,
            "default_retention_days": default_retention_days,
            "cutoff": transient_cutoff.isoformat(),
            "transient_records_deleted": len(transient_paths),
            "report_records_deleted": len(report_paths),
            "db_records_deleted": len(all_paths),
            "files_deleted": deleted_files,
            "files_missing": missing_files,
        }

    async def list_interval_analytics(
        self, project_id: uuid.UUID, limit: int = 50, offset: int = 0
    ) -> list[CameraIntervalAnalytics]:
        await self._ensure_project_exists(project_id)
        return list(await self._repo.list_interval_analytics(project_id, limit, offset))

    async def _ensure_project_exists(self, project_id: uuid.UUID) -> None:
        project = await self._repo.get_project_by_id(project_id)
        if not project:
            raise ProjectNotFoundException(project_id)

    async def _get_class_to_ru_name_map(self) -> dict[str, str]:
        eq_types = await self._dict_repo.get_equipment_types()
        mapping: dict[str, str] = {}
        for eq in eq_types:
            mapping[eq.code.lower()] = eq.name
            for ml_name in (eq.ml_class_names or []):
                mapping[ml_name.lower()] = eq.name
        return mapping

    async def get_ml_class_to_code_map(self) -> dict[str, str]:
        eq_types = await self._dict_repo.get_equipment_types()
        mapping: dict[str, str] = {}
        for eq in eq_types:
            canonical = eq.code.lower()
            mapping[canonical] = canonical
            for ml_name in (eq.ml_class_names or []):
                mapping[ml_name.lower()] = canonical
        return mapping

    async def get_project_cameras_snapshots(
        self, project_id: uuid.UUID
    ) -> list[dict]:
        await self._ensure_project_exists(project_id)

        cameras = await self._repo.get_cameras_by_project_id(project_id)
        if not cameras:
            return []

        class_name_map = await self._get_class_to_ru_name_map()
        latest_frames = await self._repo.get_latest_frames_for_all_cameras(project_id)
        frames_map = {f.camera_id: f for f in latest_frames}

        result: list[dict[str, Any]] = []
        for cam in cameras:
            frame = frames_map.get(cam.id)
            raw_b64: str | None = None
            annotated_b64: str | None = None
            captured_at: datetime | None = None
            classes_ru: list[str] = []
            det_count = 0

            if frame and frame.image_path:
                dets = frame.detection_result if isinstance(frame.detection_result, list) else []
                raw_b64, annotated_b64, classes_ru = await asyncio.to_thread(
                    _render_snapshot_sync,
                    frame.image_path,
                    dets,
                    class_name_map,
                )
                if raw_b64 is not None:
                    captured_at = frame.captured_at
                    det_count = len(dets)

            result.append({
                "camera_id": cam.id,
                "stream_url": cam.stream_url,
                "is_active": cam.is_active,
                "captured_at": captured_at,
                "raw_image_base64": raw_b64,
                "annotated_image_base64": annotated_b64,
                "detection_count": det_count,
                "detected_classes_ru": classes_ru,
            })

        return result
