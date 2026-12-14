from dataclasses import dataclass
from datetime import datetime
import uuid
from typing import Sequence
from sqlalchemy import (
    case,
    cast,
    func,
    Numeric,
    or_,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.permissions import STAFF_PROJECT_ROLES
from app.core.utils import ACTIVE_STAGE_PROGRESS_CAP
from app.db.models import (
    Alert,
    Project,
    ProjectAssignment,
    ProjectSchedule,
    ProjectType,
)


@dataclass(slots=True, frozen=True)
class ProjectRegistryRow:
    project: Project
    current_stage_name: str | None
    physical_progress_percent: float
    min_start_date: datetime | None
    max_end_date: datetime | None
    critical_alerts_count: int


class ProjectRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(
        self, project_id: uuid.UUID, *, for_update: bool = False
    ) -> Project | None:
        if for_update:
            stmt = (
                select(Project)
                .where(Project.id == project_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            return await self._session.scalar(stmt)
        return await self._session.get(Project, project_id)

    async def get_active_project_ids(self) -> list[uuid.UUID]:
        stmt = (
            select(Project.id)
            .where(Project.status == "ACTIVE")
            .order_by(Project.id.asc())
        )
        return list((await self._session.scalars(stmt)).all())

    async def get_active_project_with_cameras(
        self, project_id: uuid.UUID
    ) -> Project | None:
        stmt = (
            select(Project)
            .where(Project.id == project_id, Project.status == "ACTIVE")
            .options(selectinload(Project.cameras))
        )
        return await self._session.scalar(stmt)

    async def get_project_type_by_id(self, type_id: uuid.UUID) -> ProjectType | None:
        return await self._session.get(ProjectType, type_id)

    async def get_projects_registry(
        self,
        user_id: uuid.UUID,
        is_admin: bool = False,
        user_roles: Sequence[str] = (),
        status: str | None = None,
        alert_level: str | None = None,
        special_status: str | None = None,
        type_id: uuid.UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ProjectRegistryRow]:
        current_stage_subq = (
            select(ProjectSchedule.substage_name)
            .where(
                ProjectSchedule.project_id == Project.id,
                ProjectSchedule.status.in_(["IN_PROGRESS", "PLANNED", "DELAYED"]),
            )
            .order_by(ProjectSchedule.sequence_order.asc())
            .limit(1)
            .correlate(Project)
            .scalar_subquery()
        )

        critical_alerts_subq = (
            select(func.count(Alert.id))
            .where(
                Alert.project_id == Project.id,
                Alert.severity == "RED",
                Alert.status == "OPEN",
            )
            .correlate(Project)
            .scalar_subquery()
        )

        first_active_stage_id_subq = (
            select(ProjectSchedule.id)
            .where(
                ProjectSchedule.project_id == Project.id,
                ProjectSchedule.status.in_(["IN_PROGRESS", "DELAYED"]),
                func.now() > ProjectSchedule.base_start_date,
                ProjectSchedule.base_end_date > ProjectSchedule.base_start_date,
            )
            .order_by(ProjectSchedule.sequence_order.asc(), ProjectSchedule.id.asc())
            .limit(1)
            .correlate(Project)
            .scalar_subquery()
        )

        stage_duration_expr = func.greatest(
            func.extract("epoch", ProjectSchedule.base_end_date)
            - func.extract("epoch", ProjectSchedule.base_start_date),
            0.0,
        )
        total_duration = func.sum(stage_duration_expr)
        completed_duration = func.sum(
            case(
                (
                    ProjectSchedule.status == "COMPLETED",
                    stage_duration_expr,
                ),
                (
                    ProjectSchedule.id == first_active_stage_id_subq,
                    func.greatest(
                        func.least(
                            func.extract("epoch", func.now())
                            - func.extract("epoch", ProjectSchedule.base_start_date),
                            stage_duration_expr * ACTIVE_STAGE_PROGRESS_CAP,
                        ),
                        0.0,
                    ),
                ),
                else_=0.0,
            )
        )

        raw_progress = func.coalesce(
            (func.coalesce(completed_duration, 0.0) * 100.0)
            / func.nullif(total_duration, 0.0),
            0.0,
        )
        progress_subq = (
            select(
                func.round(
                    cast(func.least(raw_progress, 100.0), Numeric),
                    1,
                )
            )
            .where(ProjectSchedule.project_id == Project.id)
            .correlate(Project)
            .scalar_subquery()
        )

        min_start_subq = (
            select(func.min(ProjectSchedule.base_start_date))
            .where(ProjectSchedule.project_id == Project.id)
            .correlate(Project)
            .scalar_subquery()
        )
        max_end_subq = (
            select(func.max(ProjectSchedule.base_end_date))
            .where(ProjectSchedule.project_id == Project.id)
            .correlate(Project)
            .scalar_subquery()
        )

        query = select(
            Project,
            current_stage_subq.label("current_stage_name"),
            progress_subq.label("physical_progress_percent"),
            min_start_subq.label("min_start_date"),
            max_end_subq.label("max_end_date"),
            critical_alerts_subq.label("critical_alerts_count"),
        ).order_by(Project.created_at.desc())

        if not is_admin:
            active_staff_roles = [
                role for role in user_roles if role in STAFF_PROJECT_ROLES
            ]
            if not active_staff_roles:
                return []
            user_projects_subq = select(ProjectAssignment.project_id).where(
                ProjectAssignment.user_id == user_id,
                ProjectAssignment.role_in_project.in_(active_staff_roles),
            )
            query = query.where(
                or_(
                    Project.id.in_(user_projects_subq),
                    Project.creator_id == user_id,
                )
            )

        if status:
            query = query.where(Project.status == status)
        if alert_level:
            query = query.where(Project.current_alert_level == alert_level)
        if special_status:
            query = query.where(Project.current_special_status == special_status)
        if type_id:
            query = query.where(Project.type_id == type_id)

        query = query.limit(limit).offset(offset)
        rows = (await self._session.execute(query)).all()
        return [
            ProjectRegistryRow(
                project=row[0],
                current_stage_name=row[1],
                physical_progress_percent=float(row[2] or 0.0),
                min_start_date=row[3],
                max_end_date=row[4],
                critical_alerts_count=int(row[5] or 0),
            )
            for row in rows
        ]

    async def get_assignment(
        self, project_id: uuid.UUID, user_id: uuid.UUID
    ) -> ProjectAssignment | None:
        query = select(ProjectAssignment).where(
            ProjectAssignment.project_id == project_id,
            ProjectAssignment.user_id == user_id,
        )
        return await self._session.scalar(query)

    async def get_assignment_by_id(
        self, assignment_id: uuid.UUID
    ) -> ProjectAssignment | None:
        return await self._session.get(ProjectAssignment, assignment_id)

    async def get_project_assignments(
        self, project_id: uuid.UUID
    ) -> Sequence[ProjectAssignment]:
        query = (
            select(ProjectAssignment)
            .where(ProjectAssignment.project_id == project_id)
            .order_by(ProjectAssignment.assigned_at.desc())
        )
        return (await self._session.scalars(query)).all()

    async def delete_assignment(self, assignment: ProjectAssignment) -> None:
        await self._session.delete(assignment)

    def add(self, entity) -> None:
        self._session.add(entity)
