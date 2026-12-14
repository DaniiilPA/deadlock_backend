import uuid
from datetime import datetime, timezone
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    DomainException,
    EntityNotFoundException,
    ProjectNotFoundException,
)
from app.db.models import (
    Project,
    ProjectAssignment,
    SystemSetting,
    User,
)
from app.repositories.dictionary_repo import DictionaryRepository
from app.repositories.project_repo import ProjectRepository
from app.repositories.user_repo import UserRepository
from app.schemas.projects import (
    ProjectCreate,
    ProjectListItemResponse,
    ProjectUpdate,
    ProjectAssignmentCreate,
)
from app.schemas.dictionaries import SystemSettingsUpdate
from app.services.dictionary_service import DictionaryService


class ProjectService:
    def __init__(
        self,
        session: AsyncSession,
        project_repo: ProjectRepository | None = None,
        user_repo: UserRepository | None = None,
        dict_repo: DictionaryRepository | None = None,
    ) -> None:
        self._session = session
        self._repo = project_repo or ProjectRepository(session)
        self._user_repo = user_repo or UserRepository(session)
        self._dict_service = DictionaryService(session, repo=dict_repo)

    async def create_project(self, data: ProjectCreate, creator_id: uuid.UUID) -> Project:
        """Создание новой карточки ОКС в статусе DRAFT"""
        project_type = await self._repo.get_project_type_by_id(data.type_id)
        if not project_type:
            raise EntityNotFoundException("Выбранный тип проекта не существует")
        if not project_type.is_active:
            raise DomainException(
                "Выбранный тип проекта деактивирован",
                code="INACTIVE_PROJECT_TYPE",
                status_code=400,
            )

        project = Project(
            name=data.name,
            address=data.address,
            type_id=data.type_id,
            creator_id=creator_id,
            status="DRAFT",
            schedule_status="DRAFT",
            current_alert_level="GREEN",
            current_special_status="NONE",
        )
        self._repo.add(project)
        await self._session.commit()
        return project

    async def get_project(self, project_id: uuid.UUID) -> Project:
        project = await self._repo.get_by_id(project_id)
        if not project:
            raise ProjectNotFoundException(project_id)
        return project

    async def list_projects(
        self,
        current_user: User,
        status: str | None = None,
        alert_level: str | None = None,
        special_status: str | None = None,
        type_id: uuid.UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ProjectListItemResponse]:
        is_admin = "admin" in current_user.roles
        rows = await self._repo.get_projects_registry(
            user_id=current_user.id,
            is_admin=is_admin,
            user_roles=current_user.roles,
            status=status,
            alert_level=alert_level,
            special_status=special_status,
            type_id=type_id,
            limit=limit,
            offset=offset,
        )

        result: list[ProjectListItemResponse] = []
        now = datetime.now(timezone.utc)

        for row in rows:
            proj = row[0]
            stage_name = row[1]
            physical_progress = float(row[2] or 0.0)
            min_start = row[3]
            max_end = row[4]
            critical_alerts = int(row[5] or 0)

            # Календарное время: расчет по двум готовым датам
            time_elapsed = 0.0
            if min_start and max_end:
                total_span = (max_end - min_start).total_seconds()
                if total_span > 0 and now > min_start:
                    spent = (now - min_start).total_seconds()
                    time_elapsed = round((spent / total_span) * 100.0, 1)

            result.append(
                ProjectListItemResponse(
                    id=proj.id,
                    name=proj.name,
                    address=proj.address,
                    type_id=proj.type_id,
                    status=proj.status,
                    schedule_status=proj.schedule_status,
                    current_alert_level=proj.current_alert_level,
                    current_special_status=proj.current_special_status,
                    current_stage_name=stage_name,
                    physical_progress_percent=physical_progress,
                    time_elapsed_percent=time_elapsed,
                    critical_alerts_count=critical_alerts,
                    created_at=proj.created_at,
                )
            )

        return result

    async def update_project(self, project_id: uuid.UUID, data: ProjectUpdate) -> Project:
        project = await self.get_project(project_id)
        if data.name is not None:
            project.name = data.name
        if data.address is not None:
            project.address = data.address

        await self._session.commit()
        await self._session.refresh(project)
        return project

    async def get_team(self, project_id: uuid.UUID) -> list[ProjectAssignment]:
        """Получение списка назначенных на стройку сотрудников"""
        await self.get_project(project_id)
        return list(await self._repo.get_project_assignments(project_id))

    async def assign_user(
        self, project_id: uuid.UUID, data: ProjectAssignmentCreate
    ) -> ProjectAssignment:
        """Привязка прораба или инженера к конкретной стройке (по UUID или по Email)"""
        project = await self.get_project(project_id)

        raw_identifier = data.user_id.strip()
        target_user = None

        if "@" in raw_identifier:
            target_user = await self._user_repo.get_by_email(raw_identifier.lower())
        else:
            try:
                parsed_uuid = uuid.UUID(raw_identifier)
                target_user = await self._user_repo.get_active_by_id(parsed_uuid)
            except ValueError as exc:
                raise DomainException(
                    "Некорректный идентификатор: укажите валидный Email или UUID"
                ) from exc

        if not target_user:
            raise EntityNotFoundException(f"Пользователь '{raw_identifier}' не найден в системе")

        if data.role_in_project not in ("foreman", "engineer"):
            raise DomainException("Недопустимая роль. Доступны только: foreman, engineer")

        if data.role_in_project not in target_user.roles and "admin" not in target_user.roles:
            raise DomainException(
                f"У пользователя {target_user.email} нет глобальной квалификации '{data.role_in_project}'"
            )

        existing = await self._repo.get_assignment(project.id, target_user.id)
        if existing:
            raise DomainException(f"Пользователь {target_user.email} уже назначен на данный объект")

        assignment = ProjectAssignment(
            project_id=project.id,
            user_id=target_user.id,
            role_in_project=data.role_in_project,
        )
        self._repo.add(assignment)
        try:
            await self._session.commit()
        except IntegrityError as exc:
            await self._session.rollback()
            raise DomainException(
                f"Пользователь {target_user.email} уже назначен на данный объект",
                status_code=409,
            ) from exc
        return assignment

    async def remove_assignment(
        self, project_id: uuid.UUID, assignment_id: uuid.UUID
    ) -> None:
        assignment = await self._repo.get_assignment_by_id(assignment_id)
        if not assignment or assignment.project_id != project_id:
            raise EntityNotFoundException("Назначение не найдено")

        await self._repo.delete_assignment(assignment)
        await self._session.commit()

    async def update_settings(
        self, project_id: uuid.UUID, data: SystemSettingsUpdate
    ) -> SystemSetting:
        await self.get_project(project_id)
        settings = await self._repo.get_project_settings(project_id)

        if not settings:
            inherited = await self._dict_service.get_global_settings()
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
                settings = await self._repo.get_project_settings(project_id)
                if not settings:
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

    async def get_settings(self, project_id: uuid.UUID) -> SystemSetting:
        await self.get_project(project_id)
        return await self._dict_service.get_effective_settings(project_id)
