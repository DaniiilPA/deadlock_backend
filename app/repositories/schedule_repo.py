import uuid
from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import (
    EquipmentType,
    Project,
    ProjectSchedule,
    StageEquipmentRequirement,
    StageTemplate,
)


class ScheduleRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_project_status(
        self, project_id: uuid.UUID
    ) -> tuple[str, str] | None:
        stmt = select(Project.status, Project.schedule_status).where(
            Project.id == project_id
        )
        row = (await self._session.execute(stmt)).first()
        if row is None:
            return None
        return str(row[0]), str(row[1])

    async def lock_project_status(
        self, project_id: uuid.UUID
    ) -> tuple[str, str] | None:
        """Acquire FOR UPDATE lock on the Project row and read fresh (status, schedule_status)
        without expiring already-loaded ORM relationships (e.g. Project.cameras) on the session."""
        stmt = (
            select(Project.status, Project.schedule_status)
            .where(Project.id == project_id)
            .with_for_update()
        )
        row = (await self._session.execute(stmt)).first()
        if row is None:
            return None
        return str(row[0]), str(row[1])

    async def get_existing_equipment_type_codes(
        self, codes: set[str]
    ) -> set[str]:
        if not codes:
            return set()
        stmt = select(EquipmentType.code).where(EquipmentType.code.in_(codes))
        return set((await self._session.scalars(stmt)).all())

    async def get_templates_by_type_id(self, type_id: uuid.UUID) -> list[StageTemplate]:
        query = (
            select(StageTemplate)
            .where(StageTemplate.type_id == type_id)
            .order_by(StageTemplate.sequence_order.asc())
        )
        return list((await self._session.scalars(query)).all())

    async def get_schedule_by_id(self, schedule_id: uuid.UUID) -> ProjectSchedule | None:
        query = (
            select(ProjectSchedule)
            .where(ProjectSchedule.id == schedule_id)
            .options(selectinload(ProjectSchedule.equipment_requirements))
        )
        return await self._session.scalar(query)

    async def get_schedules_by_project_id(
        self, project_id: uuid.UUID, *, populate_existing: bool = False
    ) -> list[ProjectSchedule]:
        query = (
            select(ProjectSchedule)
            .where(ProjectSchedule.project_id == project_id)
            .options(selectinload(ProjectSchedule.equipment_requirements))
            .order_by(ProjectSchedule.sequence_order.asc())
        )
        if populate_existing:
            query = query.execution_options(populate_existing=True)
        return list((await self._session.scalars(query)).all())

    async def get_uncompleted_subsequent_stages(
        self, project_id: uuid.UUID, min_sequence: int
    ) -> list[ProjectSchedule]:
        query = (
            select(ProjectSchedule)
            .where(
                ProjectSchedule.project_id == project_id,
                ProjectSchedule.sequence_order >= min_sequence,
                ProjectSchedule.status != "COMPLETED"
            )
            .order_by(ProjectSchedule.sequence_order.asc())
        )
        return list((await self._session.scalars(query)).all())

    async def delete_schedules_by_project_id(self, project_id: uuid.UUID) -> None:
        await self._session.execute(
            delete(ProjectSchedule).where(ProjectSchedule.project_id == project_id)
        )

    async def delete_schedules_by_ids(
        self, project_id: uuid.UUID, schedule_ids: list[uuid.UUID]
    ) -> None:
        if not schedule_ids:
            return
        await self._session.execute(
            delete(ProjectSchedule).where(
                ProjectSchedule.project_id == project_id,
                ProjectSchedule.id.in_(schedule_ids),
            )
        )

    async def delete_equipment_by_schedule_id(self, schedule_id: uuid.UUID) -> None:
        await self._session.execute(
            delete(StageEquipmentRequirement).where(
                StageEquipmentRequirement.schedule_id == schedule_id
            )
        )

    def add(self, entity) -> None:
        self._session.add(entity)
