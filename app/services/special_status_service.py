import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Literal
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    DomainException,
    EntityNotFoundException,
    ForbiddenException,
    ProjectNotFoundException,
)
from app.core.permissions import has_project_access
from app.core.utils import ensure_utc
from app.db.models import (
    AuditTrail,
    OrangeStatusReport,
    Project,
    SpecialStatusWindow,
    User,
)
from app.repositories.alert_repo import AlertRepository
from app.repositories.project_repo import ProjectRepository

logger = logging.getLogger("special_status_service")


async def recalculate_project_alert_level(
    alert_repo: AlertRepository,
    project: Project,
    exclude_alert_id: uuid.UUID | None = None,
) -> None:
    remaining = await alert_repo.get_open_alerts_by_project(
        project_id=project.id, exclude_alert_id=exclude_alert_id
    )
    if any(a.severity == "RED" for a in remaining):
        project.current_alert_level = "RED"
    elif any(a.severity == "YELLOW" for a in remaining):
        project.current_alert_level = "YELLOW"
        if project.yellow_alert_started_at is None:
            yellow_times = [
                ensure_utc(a.triggered_at)
                for a in remaining
                if a.severity == "YELLOW" and a.triggered_at is not None
            ]
            project.yellow_alert_started_at = (
                min(yellow_times) if yellow_times else datetime.now(timezone.utc)
            )
    else:
        project.current_alert_level = "GREEN"
        project.yellow_alert_started_at = None


class SpecialStatusService:
    def __init__(
        self,
        session: AsyncSession,
        alert_repo: AlertRepository | None = None,
        project_repo: ProjectRepository | None = None,
    ) -> None:
        self._session = session
        self._alert_repo = alert_repo or AlertRepository(session)
        self._project_repo = project_repo or ProjectRepository(session)

    async def _check_engineer_permission(self, project_id: uuid.UUID, user: User) -> None:
        if "admin" in user.roles:
            return
        project = await self._project_repo.get_by_id(project_id)
        assignment = await self._project_repo.get_assignment(project_id, user.id)
        if not has_project_access(
            user.roles,
            is_creator=bool(project and project.creator_id == user.id),
            assignment_role=assignment.role_in_project if assignment else None,
            allowed_project_roles=("engineer",),
        ):
            raise ForbiddenException(
                "Недостаточно прав. Вы не назначены инженером на данный объект строительства"
            )

    async def _resolve_special_status_alerts(
        self, project_id: uuid.UUID, now: datetime
    ) -> None:
        """Close background alerts recorded while PURPLE/ORANGE special status was active
        so closing/expiring the special status does not immediately snap the project back to RED."""
        open_alerts = await self._alert_repo.get_open_alerts_by_project(
            project_id, for_update=True
        )
        changed = False
        for open_alert in open_alerts:
            if (open_alert.details or {}).get("recorded_during_special_status") in (
                "PURPLE",
                "ORANGE",
            ):
                open_alert.status = "RESOLVED"
                open_alert.resolved_at = now
                changed = True
        if changed:
            await self._session.flush()

    async def activate_special_status(
        self,
        *,
        project: Project,
        alert_id: uuid.UUID,
        status_type: Literal["PURPLE", "ORANGE"],
        current_user: User,
        target_deadline: datetime,
        reason_comment: str,
        now: datetime,
    ) -> SpecialStatusWindow:
        """Activate a PURPLE or ORANGE special status window within the caller's locked Project transaction."""
        old_window = await self._alert_repo.get_active_special_window(
            project.id, for_update=True
        )
        if old_window:
            old_window.actual_end_time = now
            old_window.close_comment = (
                "Закрыто автоматически при назначении нового спецстатуса"
            )
            # Flush closure before inserting new active window to satisfy uq_active_special_window_per_project
            await self._session.flush()

        project.current_special_status = status_type
        project.current_alert_level = "GREEN"
        project.yellow_alert_started_at = None

        window = SpecialStatusWindow(
            project_id=project.id,
            alert_id=alert_id,
            type=status_type,
            created_by_user_id=current_user.id,
            start_time=now,
            target_deadline=target_deadline,
            reason_comment=reason_comment,
            close_comment=None,
        )
        self._alert_repo.add(window)
        return window

    async def close_active_for_project(
        self,
        project: Project,
        now: datetime,
        *,
        close_comment: str,
        user_id: uuid.UUID | None = None,
        commit: bool = False,
    ) -> SpecialStatusWindow | None:
        """Close the active special status window for an already-locked Project row,
        resolve background special-status alerts, recalculate alert level, and record AuditTrail."""
        project.current_special_status = "NONE"
        await self._resolve_special_status_alerts(project.id, now)
        await recalculate_project_alert_level(self._alert_repo, project)

        active_window = await self._alert_repo.get_active_special_window(
            project.id, for_update=True
        )
        if active_window:
            active_window.actual_end_time = now
            active_window.close_comment = close_comment
            self._alert_repo.add(
                AuditTrail(
                    project_id=project.id,
                    user_id=user_id,
                    action_type="SPECIAL_STATUS_CLOSED",
                    new_values={
                        "window_id": str(active_window.id),
                        "close_comment": close_comment,
                    },
                )
            )

        if commit:
            await self._session.commit()
        return active_window

    async def close_special_status(
        self,
        window_id: uuid.UUID,
        current_user: User,
        close_comment: str,
        *,
        skip_permission_check: bool = False,
    ) -> SpecialStatusWindow:
        initial = await self._alert_repo.get_special_window_by_id(window_id)
        if not initial:
            raise EntityNotFoundException("Окно специального статуса не найдено")

        if not skip_permission_check:
            await self._check_engineer_permission(initial.project_id, current_user)

        # Enforce consistent lock order Project -> SpecialStatusWindow
        project = await self._project_repo.get_by_id(
            initial.project_id, for_update=True
        )
        window = await self._alert_repo.get_special_window_by_id(
            window_id, for_update=True
        )
        if not window:
            raise EntityNotFoundException("Окно специального статуса не найдено")

        if window.actual_end_time is not None:
            raise DomainException("Специальный статус уже закрыт")

        now = datetime.now(timezone.utc)
        window.actual_end_time = now
        window.close_comment = close_comment

        if project:
            project.current_special_status = "NONE"
            await self._resolve_special_status_alerts(project.id, now)
            await recalculate_project_alert_level(self._alert_repo, project)

        self._alert_repo.add(
            AuditTrail(
                project_id=window.project_id,
                user_id=current_user.id,
                action_type="SPECIAL_STATUS_CLOSED",
                new_values={
                    "window_id": str(window.id),
                    "close_comment": close_comment,
                },
            )
        )
        await self._session.commit()
        return window

    async def create_orange_report(
        self,
        window_id: uuid.UUID,
        current_user: User,
        is_plan_caught_up: bool,
        time_lost_hours: Decimal,
        responsible_party: str | None,
        summary_meta: dict[str, Any],
        *,
        skip_permission_check: bool = False,
    ) -> OrangeStatusReport:
        window = await self._alert_repo.get_special_window_by_id(window_id)
        if not window:
            raise EntityNotFoundException("Окно специального статуса не найдено")

        if not skip_permission_check:
            await self._check_engineer_permission(window.project_id, current_user)

        if window.type != "ORANGE":
            raise DomainException("Отчет разбора составляется только для оранжевого статуса")

        existing_report = await self._alert_repo.get_orange_report_by_window_id(window.id)
        if existing_report is not None:
            raise DomainException(
                message="Отчет разбора для данного окна оранжевого статуса уже существует",
                code="ORANGE_REPORT_ALREADY_EXISTS",
                status_code=409,
            )

        report = OrangeStatusReport(
            special_status_window_id=window.id,
            is_plan_caught_up=is_plan_caught_up,
            time_lost_hours=time_lost_hours,
            responsible_party=responsible_party,
            summary_meta=summary_meta,
        )
        self._alert_repo.add(report)
        try:
            await self._session.flush()
        except IntegrityError as exc:
            await self._session.rollback()
            raise DomainException(
                message="Отчет разбора для данного окна оранжевого статуса уже существует",
                code="ORANGE_REPORT_ALREADY_EXISTS",
                status_code=409,
            ) from exc

        self._alert_repo.add(
            AuditTrail(
                project_id=window.project_id,
                user_id=current_user.id,
                action_type="ORANGE_REPORT_CREATED",
                new_values={
                    "window_id": str(window.id),
                    "is_plan_caught_up": is_plan_caught_up,
                    "time_lost_hours": float(time_lost_hours),
                    "responsible_party": responsible_party,
                },
            )
        )
        await self._session.commit()
        return report

    async def get_current_special_status(
        self, project_id: uuid.UUID
    ) -> SpecialStatusWindow | None:
        project = await self._project_repo.get_by_id(project_id)
        if not project:
            raise ProjectNotFoundException(project_id)
        return await self._alert_repo.get_active_special_window(project_id)

    async def list_orange_reports(
        self, project_id: uuid.UUID, *, limit: int = 50, offset: int = 0
    ) -> list[OrangeStatusReport]:
        return list(
            await self._alert_repo.list_orange_reports(
                project_id, limit=limit, offset=offset
            )
        )

    async def check_and_expire_special_statuses(self) -> list[uuid.UUID]:
        now = datetime.now(timezone.utc)
        expired_windows = await self._alert_repo.get_expired_special_windows(now)
        window_refs = [(w.project_id, w.id) for w in expired_windows]
        expired_ids: list[uuid.UUID] = []

        for project_id, window_id in window_refs:
            try:
                # Enforce consistent lock order Project -> SpecialStatusWindow
                project = await self._project_repo.get_by_id(
                    project_id, for_update=True
                )
                window = await self._alert_repo.get_special_window_by_id(
                    window_id, for_update=True
                )
                if (
                    not window
                    or window.actual_end_time is not None
                    or ensure_utc(window.target_deadline) > now
                ):
                    await self._session.rollback()
                    continue

                window.actual_end_time = now
                window.close_comment = (
                    "Срок дедлайна истек. Режим снят автоматически планировщиком."
                )

                if project and project.current_special_status == window.type:
                    project.current_special_status = "NONE"
                    await self._resolve_special_status_alerts(project.id, now)
                    await recalculate_project_alert_level(self._alert_repo, project)

                self._alert_repo.add(
                    AuditTrail(
                        project_id=window.project_id,
                        action_type="SPECIAL_STATUS_EXPIRED",
                        new_values={
                            "window_id": str(window.id),
                            "type": window.type,
                            "expired_at": now.isoformat(),
                        },
                    )
                )
                await self._session.commit()
                expired_ids.append(window.id)
            except Exception:
                await self._session.rollback()
                logger.exception(
                    "Failed to expire special status window %s for project %s",
                    window_id,
                    project_id,
                )

        return expired_ids
