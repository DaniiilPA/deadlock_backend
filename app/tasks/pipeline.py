import asyncio
import logging

from app.db.session import engine
from app.tasks.analytics import run_analytics_task
from app.tasks.scheduler import start_scheduler, stop_scheduler
from app.tasks.vision import run_vision_task

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] [PIPELINE] %(message)s")
logger = logging.getLogger("pipeline")


async def main() -> None:
    logger.info("Запуск воркера видеоаналитики и фонового планировщика")
    start_scheduler()
    try:
        await asyncio.gather(
            run_vision_task(),
            run_analytics_task(),
        )
    finally:
        stop_scheduler()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
