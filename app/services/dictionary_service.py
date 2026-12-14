import uuid
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import EquipmentType, ProjectType, SystemSetting
from app.repositories.dictionary_repo import DictionaryRepository
from app.schemas.dictionaries import SystemSettingsUpdate

DEFAULT_YELLOW_TO_RED_TIMEOUT_HOURS = 48
DEFAULT_IDLE_THRESHOLD_MINUTES = 30
DEFAULT_FRAME_RETENTION_DAYS = 7
DEFAULT_WORK_DAY_START_HOUR = 7
DEFAULT_WORK_DAY_END_HOUR = 22
DEFAULT_SITE_TIMEZONE = "Europe/Moscow"


class DictionaryService:
    def __init__(
        self,
        session: AsyncSession,
        repo: DictionaryRepository | None = None,
    ) -> None:
        self._session = session
        self._repo = repo or DictionaryRepository(session)

    @staticmethod
    def _default_settings(project_id: uuid.UUID | None = None) -> SystemSetting:
        return SystemSetting(
            project_id=project_id,
            yellow_to_red_timeout_hours=DEFAULT_YELLOW_TO_RED_TIMEOUT_HOURS,
            idle_threshold_minutes=DEFAULT_IDLE_THRESHOLD_MINUTES,
            frame_retention_days=DEFAULT_FRAME_RETENTION_DAYS,
            work_day_start_hour=DEFAULT_WORK_DAY_START_HOUR,
            work_day_end_hour=DEFAULT_WORK_DAY_END_HOUR,
            site_timezone=DEFAULT_SITE_TIMEZONE,
        )

    async def list_project_types(self) -> list[ProjectType]:
        return list(await self._repo.get_project_types())

    async def list_equipment_types(self) -> list[EquipmentType]:
        return list(await self._repo.get_equipment_types())

    async def get_global_settings(self) -> SystemSetting:
        settings = await self._repo.get_global_settings()
        if not settings:
            return self._default_settings(project_id=None)
        return settings

    async def get_effective_settings(self, project_id: uuid.UUID) -> SystemSetting:
        """Resolve per-project settings override, falling back to global settings and system defaults."""
        project_settings = await self._repo.get_project_settings(project_id)
        if project_settings is not None:
            return project_settings
        return await self.get_global_settings()

    async def upsert_settings(
        self,
        data: SystemSettingsUpdate,
        *,
        project_id: uuid.UUID | None = None,
    ) -> SystemSetting:
        """Create or update global (project_id=None) or per-project SystemSetting safely under races."""
        settings = (
            await self._repo.get_global_settings()
            if project_id is None
            else await self._repo.get_project_settings(project_id)
        )
        if settings is None:
            inherited = (
                self._default_settings(project_id=None)
                if project_id is None
                else await self.get_global_settings()
            )
            settings = SystemSetting(
                project_id=project_id,
                yellow_to_red_timeout_hours=data.yellow_to_red_timeout_hours,
                idle_threshold_minutes=data.idle_threshold_minutes,
                frame_retention_days=data.frame_retention_days,
                work_day_start_hour=(
                    data.work_day_start_hour
                    if data.work_day_start_hour is not None
                    else inherited.work_day_start_hour
                ),
                work_day_end_hour=(
                    data.work_day_end_hour
                    if data.work_day_end_hour is not None
                    else inherited.work_day_end_hour
                ),
                site_timezone=(
                    data.site_timezone
                    if data.site_timezone is not None
                    else inherited.site_timezone
                ),
            )
            self._repo.add(settings)
            try:
                await self._session.commit()
                return settings
            except IntegrityError:
                await self._session.rollback()
                settings = (
                    await self._repo.get_global_settings()
                    if project_id is None
                    else await self._repo.get_project_settings(project_id)
                )
                if settings is None:
                    raise

        settings.yellow_to_red_timeout_hours = data.yellow_to_red_timeout_hours
        settings.idle_threshold_minutes = data.idle_threshold_minutes
        settings.frame_retention_days = data.frame_retention_days
        if data.work_day_start_hour is not None:
            settings.work_day_start_hour = data.work_day_start_hour
        if data.work_day_end_hour is not None:
            settings.work_day_end_hour = data.work_day_end_hour
        if data.site_timezone is not None:
            settings.site_timezone = data.site_timezone
        await self._session.commit()
        return settings

    async def update_global_settings(self, data: SystemSettingsUpdate) -> SystemSetting:
        return await self.upsert_settings(data, project_id=None)
