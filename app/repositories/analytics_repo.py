import uuid
from typing import Sequence
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import (
    AuditTrail,
    CameraIntervalAnalytics,
    OrangeStatusReport,
    Project,
    ProjectSchedule,
    User,
)


class AnalyticsRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_project_for_summary(self, project_id: uuid.UUID) -> Project | None:
        query = (
            select(Project)
            .where(Project.id == project_id)
            .options(
                selectinload(Project.schedules).selectinload(
                    ProjectSchedule.equipment_requirements
                ),
            )
        )
        return await self._session.scalar(query)

    async def get_latest_project_interval(
        self, project_id: uuid.UUID
    ) -> CameraIntervalAnalytics | None:
        """Return the latest project-wide interval summary (camera_id IS NULL),
        falling back to the single latest row for legacy per-camera records."""
        project_wide_query = (
            select(CameraIntervalAnalytics)
            .where(
                CameraIntervalAnalytics.project_id == project_id,
                CameraIntervalAnalytics.camera_id.is_(None),
            )
            .order_by(
                CameraIntervalAnalytics.interval_end.desc(),
                CameraIntervalAnalytics.created_at.desc(),
                CameraIntervalAnalytics.id.desc(),
            )
            .limit(1)
        )
        project_wide = await self._session.scalar(project_wide_query)
        if project_wide is not None:
            return project_wide

        fallback_query = (
            select(CameraIntervalAnalytics)
            .where(CameraIntervalAnalytics.project_id == project_id)
            .order_by(
                CameraIntervalAnalytics.interval_end.desc(),
                CameraIntervalAnalytics.created_at.desc(),
                CameraIntervalAnalytics.id.desc(),
            )
            .limit(1)
        )
        return await self._session.scalar(fallback_query)

    async def get_department_counts(self) -> dict[str, int]:
        # Projects in PURPLE/ORANGE special status have alert_level='GREEN' and must not be double-counted
        not_special = or_(
            Project.current_special_status.is_(None),
            Project.current_special_status.notin_(("PURPLE", "ORANGE")),
        )
        stmt = select(
            func.count(Project.id).label("total_projects"),
            func.count(Project.id)
            .filter(not_special, Project.current_alert_level == "GREEN")
            .label("green_count"),
            func.count(Project.id)
            .filter(not_special, Project.current_alert_level == "YELLOW")
            .label("yellow_count"),
            func.count(Project.id)
            .filter(not_special, Project.current_alert_level == "RED")
            .label("red_count"),
            func.count(Project.id)
            .filter(Project.current_special_status == "PURPLE")
            .label("purple_count"),
            func.count(Project.id)
            .filter(Project.current_special_status == "ORANGE")
            .label("orange_count"),
        )
        row = (await self._session.execute(stmt)).one()
        return {
            "total_projects": int(row.total_projects or 0),
            "green_count": int(row.green_count or 0),
            "yellow_count": int(row.yellow_count or 0),
            "red_count": int(row.red_count or 0),
            "purple_count": int(row.purple_count or 0),
            "orange_count": int(row.orange_count or 0),
        }

    async def get_total_time_lost_hours(self) -> float:
        query = select(func.coalesce(func.sum(OrangeStatusReport.time_lost_hours), 0.0))
        return float(await self._session.scalar(query) or 0.0)

    async def get_audit_trail(
        self,
        project_id: uuid.UUID,
        action_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[tuple[AuditTrail, str | None]]:
        query = (
            select(AuditTrail, User.email)
            .outerjoin(User, User.id == AuditTrail.user_id)
            .where(AuditTrail.project_id == project_id)
            .order_by(AuditTrail.created_at.desc())
        )
        if action_type:
            query = query.where(AuditTrail.action_type == action_type)

        query = query.limit(limit).offset(offset)
        return (await self._session.execute(query)).all()
