import asyncio
from datetime import datetime, timezone
import logging
import os
import threading
import httpx
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.url_safety import UnsafeStreamURLError, resolve_camera_stream_target
from app.core.worker_config import get_worker_config
from app.db.models import CameraFrameAnalysis, Project
from app.db.session import AsyncSessionLocal
from app.ml.model import ModelPipeline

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

        await asyncio.to_thread(_write_bytes_sync, target_path, bytes(buf))
        return True
    except Exception as e:
        logger.warning("Сбой связи с камерой %s: %s", stream_url, e)
        return False


async def run_vision_task():
    logger.info("Vision worker запущен")
    os.makedirs(settings.STORAGE_DIR, exist_ok=True)

    async with httpx.AsyncClient(follow_redirects=False) as http_client:
        while True:
            cfg = get_worker_config()

            try:
                async with AsyncSessionLocal() as session:
                    stmt = (
                        select(Project)
                        .where(Project.status == "ACTIVE")
                        .options(selectinload(Project.cameras))
                    )
                    projects = (await session.scalars(stmt)).all()
                    now = datetime.now(timezone.utc)

                    for project in projects:
                        for camera in project.cameras:
                            if not camera.is_active:
                                continue

                            filename = f"cam_{camera.id}_{int(now.timestamp())}.jpg"
                            target_path = os.path.join(settings.STORAGE_DIR, filename)

                            success = await fetch_camera_frame(http_client, camera.stream_url, target_path)
                            if not success:
                                continue

                            detections, embeddings = await asyncio.to_thread(
                                _process_frame_sync, target_path
                            )

                            session.add(CameraFrameAnalysis(
                                camera_id=camera.id,
                                project_id=project.id,
                                captured_at=now,
                                image_path=target_path,
                                detection_result=detections,
                                embeddings_data=embeddings,
                                processed_at=now,
                                is_saved_for_report=False,
                            ))

                    await session.commit()
            except Exception as e:
                logger.error("Ошибка в vision task: %s", e)

            await asyncio.sleep(cfg.capture_interval_sec)


if __name__ == "__main__":
    asyncio.run(run_vision_task())
