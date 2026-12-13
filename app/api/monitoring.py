import uuid
from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import (
    get_db,
    require_project_access,
    require_roles,
)
from app.db.models import User
from app.schemas import (
    CameraCreate,
    CameraResponse,
    CameraSnapshotResponse,
    CameraUpdate,
    IntervalAnalyticsResponse,
    MessageResponse,
    WorkerRuntimeConfig,
)
from app.services.monitoring_service import MonitoringService

router = APIRouter(tags=["Monitoring"])


def get_monitoring_service(session: AsyncSession = Depends(get_db)) -> MonitoringService:
    return MonitoringService(session)


@router.get(
    "/projects/{project_id}/cameras",
    response_model=list[CameraResponse],
    summary="Список камер объекта",
)
async def get_project_cameras(
    project_id: uuid.UUID,
    service: MonitoringService = Depends(get_monitoring_service),
    current_user: User = Depends(require_project_access()),
):
    return await service.list_cameras(project_id)


@router.post(
    "/projects/{project_id}/cameras",
    response_model=CameraResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Добавление камеры на стройплощадку (Прораб / Инженер объекта / Админ)",
)
async def create_camera(
    project_id: uuid.UUID,
    payload: CameraCreate,
    service: MonitoringService = Depends(get_monitoring_service),
    current_user: User = Depends(require_project_access("foreman", "engineer")),
):
    return await service.create_camera(project_id, payload)


@router.patch(
    "/cameras/{camera_id}",
    response_model=CameraResponse,
    summary="Редактирование/отключение камеры",
)
async def update_camera(
    camera_id: uuid.UUID,
    payload: CameraUpdate,
    service: MonitoringService = Depends(get_monitoring_service),
    current_user: User = Depends(require_roles("admin", "foreman", "engineer")),
):
    return await service.update_camera(camera_id, payload, current_user)


@router.delete(
    "/cameras/{camera_id}",
    response_model=MessageResponse,
    summary="Удаление камеры",
)
async def delete_camera(
    camera_id: uuid.UUID,
    service: MonitoringService = Depends(get_monitoring_service),
    current_user: User = Depends(require_roles("admin", "foreman", "engineer")),
):
    await service.delete_camera(camera_id, current_user)
    return MessageResponse(message="Камера успешно удалена")


@router.get(
    "/projects/{project_id}/interval-analytics",
    response_model=list[IntervalAnalyticsResponse],
    summary="История интервальной активности объекта для графиков",
)
async def list_interval_analytics(
    project_id: uuid.UUID,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    service: MonitoringService = Depends(get_monitoring_service),
    current_user: User = Depends(require_project_access()),
):
    return await service.list_interval_analytics(project_id, limit, offset)


@router.get(
    "/monitoring/worker-config",
    response_model=WorkerRuntimeConfig,
    summary="Получение текущих настроек видеоаналитики и воркера (Только Админ)",
)
async def get_runtime_worker_config(
    service: MonitoringService = Depends(get_monitoring_service),
    current_user: User = Depends(require_roles("admin")),
):
    """Показывает текущие интервалы опроса, высоту матрицы и активный сценарий."""
    return await service.get_worker_config()


@router.put(
    "/monitoring/worker-config",
    response_model=WorkerRuntimeConfig,
    summary="Изменение параметров воркера на лету (НЕ ДОБАВЛЯТЬ НА ФРОНТ)",
)
async def update_runtime_worker_config(
    payload: WorkerRuntimeConfig,
    service: MonitoringService = Depends(get_monitoring_service),
    current_user: User = Depends(require_roles("admin")),
):
    return await service.update_worker_config(payload)


@router.get(
    "/projects/{project_id}/cameras/snapshots",
    response_model=list[CameraSnapshotResponse],
    summary="Получение последних снимков со всех камер объекта (чистое + с разметкой)",
)
async def get_project_cameras_snapshots(
    project_id: uuid.UUID,
    service: MonitoringService = Depends(get_monitoring_service),
    current_user: User = Depends(require_project_access()),
):
    return await service.get_project_cameras_snapshots(project_id)
