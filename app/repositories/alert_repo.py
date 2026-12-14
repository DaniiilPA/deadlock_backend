import uuid
from datetime import datetime
from typing import Sequence
from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Alert,
    OrangeStatusReport,
    Project,
    SpecialStatusWindow,
)


class AlertRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_alert_by_id(
        self, alert_id: uuid.UUID, *, for_update: bool = False
    ) -> Alert | None:
        query = select(Alert).where(Alert.id == alert_id)
        if for_update:
            query = query.with_for_update().execution_options(
                populate_existing=True
            )
        return await self._session.scalar(query)

    async def get_open_alert_by_project(self, project_id: uuid.UUID) -> Alert | None:
        query = (
            select(Alert)
            .where(Alert.project_id == project_id, Alert.status == "OPEN")
            .order_by(
                case((Alert.severity == "RED", 0), else_=1),
                Alert.triggered_at.desc(),
            )
            .limit(1)
        )
        return await self._session.scalar(query)

    async def list_alerts(
        self,
        project_id: uuid.UUID | None = None,
        severity: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[Alert]:
        query = select(Alert).order_by(Alert.triggered_at.desc())
        if project_id:
            query = query.where(Alert.project_id == project_id)
        if severity:
            query = query.where(Alert.severity == severity)
        if status:
            query = query.where(Alert.status == status)

        query = query.limit(limit).offset(offset)
        return (await self._session.scalars(query)).all()

    async def get_active_alert_by_project(self, project_id: uuid.UUID) -> Alert | None:
        query = (
            select(Alert)
            .where(Alert.project_id == project_id, Alert.status == "OPEN")
            .order_by(Alert.triggered_at.desc())
            .limit(1)
        )
        return await self._session.scalar(query)

    async def get_alerts_ready_to_escalate(self, now: datetime) -> Sequence[Alert]:
        query = (
            select(Alert)
            .join(Project, Project.id == Alert.project_id)
            .where(
                Project.status == "ACTIVE",
                Project.current_special_status == "NONE",
                Alert.status == "OPEN",
                Alert.escalate_at.is_not(None),
                Alert.escalate_at <= now,
            )
            .order_by(Alert.project_id.asc(), Alert.id.asc())
        )
        return (await self._session.scalars(query)).all()

    async def get_open_alerts_by_project(
        self,
        project_id: uuid.UUID,
        exclude_alert_id: uuid.UUID | None = None,
        *,
        for_update: bool = False,
    ) -> Sequence[Alert]:
        query = select(Alert).where(
            Alert.project_id == project_id,
            Alert.status == "OPEN",
        )
        if exclude_alert_id:
            query = query.where(Alert.id != exclude_alert_id)
        if for_update:
            query = query.with_for_update().execution_options(populate_existing=True)
        return (await self._session.scalars(query)).all()

    async def get_project_by_id(
        self, project_id: uuid.UUID, *, for_update: bool = False
    ) -> Project | None:
        if for_update:
            query = (
                select(Project)
                .where(Project.id == project_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            return await self._session.scalar(query)
        return await self._session.get(Project, project_id)

    async def get_special_window_by_id(
        self, window_id: uuid.UUID, *, for_update: bool = False
    ) -> SpecialStatusWindow | None:
        if for_update:
            query = (
                select(SpecialStatusWindow)
                .where(SpecialStatusWindow.id == window_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            return await self._session.scalar(query)
        return await self._session.get(SpecialStatusWindow, window_id)

    async def get_active_special_window(
        self, project_id: uuid.UUID, *, for_update: bool = False
    ) -> SpecialStatusWindow | None:
        query = (
            select(SpecialStatusWindow)
            .where(
                SpecialStatusWindow.project_id == project_id,
                SpecialStatusWindow.actual_end_time.is_(None),
            )
            .order_by(SpecialStatusWindow.start_time.desc())
            .limit(1)
        )
        if for_update:
            query = query.with_for_update().execution_options(populate_existing=True)
        return await self._session.scalar(query)

    async def get_expired_special_windows(
        self, now: datetime
    ) -> Sequence[SpecialStatusWindow]:
        query = (
            select(SpecialStatusWindow)
            .where(
                SpecialStatusWindow.actual_end_time.is_(None),
                SpecialStatusWindow.target_deadline <= now,
            )
            .order_by(
                SpecialStatusWindow.project_id.asc(),
                SpecialStatusWindow.id.asc(),
            )
        )
        return (await self._session.scalars(query)).all()

    async def get_orange_report_by_window_id(
        self, window_id: uuid.UUID
    ) -> OrangeStatusReport | None:
        query = select(OrangeStatusReport).where(
            OrangeStatusReport.special_status_window_id == window_id
        )
        return await self._session.scalar(query)

    async def list_orange_reports(
        self, project_id: uuid.UUID, *, limit: int = 50, offset: int = 0
    ) -> Sequence[OrangeStatusReport]:
        query = (
            select(OrangeStatusReport)
            .join(
                SpecialStatusWindow,
                SpecialStatusWindow.id == OrangeStatusReport.special_status_window_id,
            )
            .where(SpecialStatusWindow.project_id == project_id)
            .order_by(OrangeStatusReport.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        return (await self._session.scalars(query)).all()

    def add(self, entity) -> None:
        self._session.add(entity)
