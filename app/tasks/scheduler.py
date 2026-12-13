import logging
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.db.session import AsyncSessionLocal
from app.services.alert_service import AlertService
from app.services.auth_service import AuthService
from app.services.monitoring_service import MonitoringService
from app.services.schedule_service import ScheduleService

logger = logging.getLogger("scheduler")
scheduler = AsyncIOScheduler()


async def check_escalations_job() -> None:
    async with AsyncSessionLocal() as session:
        try:
            alert_service = AlertService(session)
            escalated_ids = await alert_service.check_and_escalate_alerts()
            if escalated_ids:
                logger.info("Escalated %d alert(s) to RED: %s", len(escalated_ids), escalated_ids)

            expired_window_ids = await alert_service.check_and_expire_special_statuses()
            if expired_window_ids:
                logger.info("Auto-expired %d special status window(s): %s", len(expired_window_ids), expired_window_ids)
        except Exception as e:
            logger.error("Error during alert escalation check: %s", e)

async def sync_stages_job() -> None:
    async with AsyncSessionLocal() as session:
        try:
            schedule_service = ScheduleService(session)
            await schedule_service.sync_all_active_projects_stages()
        except Exception as e:
            logger.error("Error syncing project stages: %s", e)

async def cleanup_frames_job() -> None:
    async with AsyncSessionLocal() as session:
        try:
            service = MonitoringService(session)
            stats = await service.cleanup_frames_by_policy()

            if stats["db_records_deleted"] > 0:
                logger.info(
                    "Cleanup кадров: удалено %d записей БД (сырых: %d, отчётных: %d), %d файлов "
                    "(retention %d мин / %d дн, отсутствовало %d файлов)",
                    stats["db_records_deleted"],
                    stats["transient_records_deleted"],
                    stats["report_records_deleted"],
                    stats["files_deleted"],
                    stats["retention_minutes"],
                    stats["default_retention_days"],
                    stats["files_missing"],
                )
        except Exception as e:
            logger.error("Ошибка cleanup_frames_job: %s", e)


async def cleanup_refresh_tokens_job() -> None:
    async with AsyncSessionLocal() as session:
        try:
            auth_service = AuthService(session)
            deleted_count = await auth_service.cleanup_stale_refresh_tokens()
            if deleted_count > 0:
                logger.info(
                    "Cleanup refresh_tokens: удалено %d устаревших/неактивных токенов",
                    deleted_count,
                )
        except Exception as e:
            logger.error("Ошибка cleanup_refresh_tokens_job: %s", e)


def start_scheduler() -> None:
    scheduler.add_job(
        check_escalations_job,
        "interval",
        seconds=60,
        id="check_escalations",
        replace_existing=True,
    )
    scheduler.add_job(
        sync_stages_job,
        "interval",
        minutes=5,
        id="sync_stages",
        replace_existing=True,
    )
    scheduler.add_job(
        cleanup_frames_job,
        "interval",
        minutes=1,
        id="cleanup_frames",
        replace_existing=True,
    )
    scheduler.add_job(
        cleanup_refresh_tokens_job,
        "interval",
        hours=1,
        id="cleanup_refresh_tokens",
        replace_existing=True,
    )
    if not scheduler.running:
        scheduler.start()
    logger.info(
        "Background scheduler started (escalations: 60s, stages: 5m, frames: 1m, tokens: 1h)"
    )


def stop_scheduler() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)
        logger.info("Background scheduler stopped")
