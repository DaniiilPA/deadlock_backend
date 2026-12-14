import asyncio
import logging

from app.db.session import engine
from app.tasks.analytics import run_analytics_task
from app.tasks.scheduler import start_scheduler, stop_scheduler
from app.tasks.vision import run_vision_task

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
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
    )
    asyncio.run(main())
