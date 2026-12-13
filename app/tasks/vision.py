import asyncio
from datetime import datetime, timezone
import logging
import os
import threading
import uuid
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.url_safety import UnsafeStreamURLError, resolve_camera_stream_target
from app.db.models import Project
from app.db.session import AsyncSessionLocal
from app.ml.model import ModelPipeline
from app.schemas.monitoring import WorkerRuntimeConfig
from app.services.monitoring_service import MonitoringService

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] [VISION] %(message)s")
logger = logging.getLogger("vision")

MAX_FRAME_BYTES = 15 * 1024 * 1024

_ml_pipeline: ModelPipeline | None = None
_ml_pipeline_lock = threading.Lock()


def get_ml_pipeline() -> ModelPipeline:
    global _ml_pipeline
    if _ml_pipeline is None:
        with _ml_pipeline_lock:
            if _ml_pipeline is None:
                _ml_pipeline = ModelPipeline()
    return _ml_pipeline


def _process_frame_sync(image_path: str):
    return get_ml_pipeline().process_frame(image_path)


def _write_bytes_sync(target_path: str, payload: bytes) -> None:
    with open(target_path, "wb") as f:
        f.write(payload)


def _is_supported_image_bytes(header: bytes) -> bool:
    return (
        header.startswith(b"\xff\xd8\xff")
        or header.startswith(b"\x89PNG\r\n\x1a\n")
        or (len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP")
        or header.startswith(b"BM")
    )


def _remove_file_quietly(target_path: str) -> None:
    try:
        os.remove(target_path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("Не удалось удалить временный кадр %s: %s", target_path, exc)


async def fetch_camera_frame(client: httpx.AsyncClient, stream_url: str, target_path: str) -> bool:
    try:
        target = await asyncio.to_thread(resolve_camera_stream_target, stream_url)
    except UnsafeStreamURLError as exc:
        logger.warning("Заблокирован небезопасный URL камеры %s: %s", stream_url, exc)
        return False

    headers = {"Host": target.host_header} if target.host_header else None
    extensions = {"sni_hostname": target.sni_hostname} if target.sni_hostname else None

    try:
        async with client.stream(
            "GET",
            target.request_url,
            headers=headers,
            extensions=extensions,
            timeout=4.0,
            follow_redirects=False,
        ) as resp:
            if resp.status_code != 200:
                logger.warning("Камера %s вернула статус HTTP %d", stream_url, resp.status_code)
                return False

            content_type = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            if (
                content_type
                and not content_type.startswith("image/")
                and content_type not in ("application/octet-stream", "binary/octet-stream")
            ):
                logger.warning(
                    "Камера %s вернула не-изображение (Content-Type=%s)",
                    stream_url,
                    content_type,
                )
                return False

            content_length = resp.headers.get("content-length")
            if content_length and content_length.strip().isdigit():
                if int(content_length.strip()) > MAX_FRAME_BYTES:
                    logger.warning(
                        "Слишком большой кадр с камеры %s (Content-Length=%s)",
                        stream_url,
                        content_length,
                    )
                    return False

            buf = bytearray()
            async for chunk in resp.aiter_bytes():
                if not chunk:
                    continue
                if len(buf) + len(chunk) > MAX_FRAME_BYTES:
                    logger.warning(
                        "Превышен лимит размера кадра (%d байт) с камеры %s",
                        MAX_FRAME_BYTES,
                        stream_url,
                    )
                    return False
                buf.extend(chunk)

            if not buf:
                logger.warning("Камера %s вернула пустое тело ответа", stream_url)
                return False

            if not _is_supported_image_bytes(bytes(buf[:16])):
                logger.warning(
                    "Камера %s вернула повреждённые или не-графические байты (header=%r)",
                    stream_url,
                    bytes(buf[:8]),
                )
                return False

        await asyncio.to_thread(_write_bytes_sync, target_path, bytes(buf))
        return True
    except Exception as e:
        await asyncio.to_thread(_remove_file_quietly, target_path)
        logger.warning("Сбой связи с камерой %s: %s", stream_url, e)
        return False


async def capture_active_projects_once(
    http_client: httpx.AsyncClient,
    session: AsyncSession,
) -> int:
    """Capture and process one frame for every active camera of every ACTIVE project,
    isolating per-camera errors and cleaning up orphan JPEGs on failure."""
    await asyncio.to_thread(os.makedirs, settings.STORAGE_DIR, exist_ok=True)
    monitoring = MonitoringService(session)

    stmt = (
        select(Project)
        .where(Project.status == "ACTIVE")
        .options(selectinload(Project.cameras))
    )
    projects = (await session.scalars(stmt)).all()

    # Extract plain values up front so a per-camera rollback never expires iterated ORM objects
    camera_targets: list[tuple[uuid.UUID, uuid.UUID, str]] = [
        (project.id, camera.id, camera.stream_url)
        for project in projects
        for camera in project.cameras
        if camera.is_active
    ]

    saved_count = 0
    for project_id, camera_id, stream_url in camera_targets:
        captured_at = datetime.now(timezone.utc)
        filename = f"cam_{camera_id}_{int(captured_at.timestamp())}_{uuid.uuid4().hex[:8]}.jpg"
        target_path = os.path.join(settings.STORAGE_DIR, filename)

        success = await fetch_camera_frame(http_client, stream_url, target_path)
        if not success:
            continue

        try:
            detections, embeddings = await asyncio.to_thread(
                _process_frame_sync, target_path
            )
            await monitoring.record_frame_analysis(
                camera_id=camera_id,
                project_id=project_id,
                captured_at=captured_at,
                image_path=target_path,
                detections=detections,
                embeddings=embeddings,
                commit=True,
            )
            saved_count += 1
        except Exception as exc:
            await session.rollback()
            await asyncio.to_thread(_remove_file_quietly, target_path)
            logger.error("Ошибка обработки кадра камеры %s: %s", camera_id, exc)

    return saved_count


async def run_vision_task():
    logger.info("Vision worker запущен")
    await asyncio.to_thread(os.makedirs, settings.STORAGE_DIR, exist_ok=True)

    async with httpx.AsyncClient(follow_redirects=False) as http_client:
        while True:
            cfg = WorkerRuntimeConfig()

            try:
                async with AsyncSessionLocal() as session:
                    cfg = await MonitoringService(session).get_worker_config()
                    await capture_active_projects_once(http_client, session)
            except Exception as e:
                logger.error("Ошибка в vision task: %s", e)

            await asyncio.sleep(cfg.capture_interval_sec)


if __name__ == "__main__":
    asyncio.run(run_vision_task())
