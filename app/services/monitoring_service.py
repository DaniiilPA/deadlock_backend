import os
import uuid
from datetime import datetime, timedelta, timezone
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DomainException, EntityNotFoundException, ProjectNotFoundException
from app.core.imaging import image_file_to_base64, render_annotated_frame
from app.core.url_safety import UnsafeStreamURLError, validate_camera_stream_url
from app.db.models import Camera, CameraIntervalAnalytics, User
from app.repositories.dictionary_repo import DictionaryRepository
from app.repositories.monitoring_repo import MonitoringRepository
from app.repositories.project_repo import ProjectRepository
from app.schemas.monitoring import CameraCreate, CameraUpdate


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
        if project and project.creator_id == user.id:
            return
        assignment = await self._project_repo.get_assignment(camera.project_id, user.id)
        if not assignment or assignment.role_in_project not in ("foreman", "engineer"):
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
        camera = await self._repo.get_camera_by_id(camera_id)
        if not camera:
            raise EntityNotFoundException(f"Камера {camera_id} не найдена")

        await self._check_camera_permission(camera, current_user)

        await self._repo.delete_camera(camera)
        await self._session.commit()

    async def cleanup_old_frames(self, retention_minutes: int) -> dict:
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=retention_minutes)

        paths = await self._repo.delete_frames_before(cutoff)
        await self._session.commit()

        deleted_files = 0
        missing_files = 0
        for p in paths:
            if os.path.exists(p):
                os.remove(p)
                deleted_files += 1
            else:
                missing_files += 1

        return {
            "retention_minutes": retention_minutes,
            "cutoff": cutoff.isoformat(),
            "db_records_deleted": len(paths),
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
        mapping = {}
        for eq in eq_types:
            mapping[eq.code.lower()] = eq.name
            for ml_name in (eq.ml_class_names or []):
                mapping[ml_name.lower()] = eq.name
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

        result = []
        for cam in cameras:
            frame = frames_map.get(cam.id)
            raw_b64 = None
            annotated_b64 = None
            captured_at = None
            classes_ru = []
            det_count = 0

            if frame and frame.image_path and os.path.exists(frame.image_path):
                captured_at = frame.captured_at
                dets = frame.detection_result or []
                det_count = len(dets)
                try:
                    raw_b64 = image_file_to_base64(frame.image_path)
                    annotated_b64, classes_ru = render_annotated_frame(
                        frame.image_path, dets, class_name_map
                    )
                except Exception:
                    raw_b64, annotated_b64, classes_ru = None, None, []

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
