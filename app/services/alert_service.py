import logging
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Any
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.alert_rules import (
    aggregate_summary,
    reconcile_violations,
)
from app.core.exceptions import (
    DomainException,
    EntityNotFoundException,
    ForbiddenException,
    ProjectNotFoundException,
)
from app.core.permissions import has_project_access
from app.core.site_compliance import ViolationCandidate
from app.core.utils import ensure_utc
from app.db.models import (
    Alert,
    AlertResolution,
    AuditTrail,
    User,
)
from app.repositories.alert_repo import AlertRepository
from app.repositories.monitoring_repo import MonitoringRepository
from app.repositories.project_repo import ProjectRepository
from app.schemas import AlertResolveRequest, AlertTriggerRequest
from app.services.special_status_service import (
    SpecialStatusService,
    recalculate_project_alert_level,
)

logger = logging.getLogger("alert_service")


class AlertService:
    def __init__(
        self,
        session: AsyncSession,
        alert_repo: AlertRepository | None = None,
        project_repo: ProjectRepository | None = None,
        monitoring_repo: MonitoringRepository | None = None,
        special_status_service: SpecialStatusService | None = None,
    ) -> None:
        self._session = session
        self._repo = alert_repo or AlertRepository(session)
        self._project_repo = project_repo or ProjectRepository(session)
        self._monitoring_repo = monitoring_repo or MonitoringRepository(session)
        self._special_status_service = special_status_service or SpecialStatusService(
            session, alert_repo=self._repo, project_repo=self._project_repo
        )

    @staticmethod
    def _parse_uuid_safe(value):
        if not value:
            return None
        if isinstance(value, uuid.UUID):
            return value
        try:
            return uuid.UUID(str(value))
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _parse_dt_safe(value):
        if not value:
            return None
        if isinstance(value, datetime):
            return ensure_utc(value)
        try:
            return ensure_utc(datetime.fromisoformat(str(value)))
        except (ValueError, TypeError):
            return None

    def _build_violation(
        self, data: AlertTriggerRequest | ViolationCandidate, now: datetime
    ) -> dict:
        escalate_at = None
        if data.severity == "YELLOW" and data.escalation_hours is not None:
            escalate_at = (now + timedelta(hours=data.escalation_hours)).isoformat()

        details = data.details or {}
        violation = {
            "type": data.trigger_type,
            "severity": data.severity,
            "message": str(details.get("message") or ""),
            "schedule_id": str(data.schedule_id) if data.schedule_id else None,
            "frame_id": str(data.trigger_frame_id) if data.trigger_frame_id else None,
            "created_at": now.isoformat(),
            "escalate_at": escalate_at,
            "yellow_escalated_at": None,
            "details": details,
        }
        if "is_critical_path" in details:
            violation["is_critical_path"] = bool(details["is_critical_path"])
        return violation

    def _collect_violation_frame_ids(
        self,
        violations: list[dict[str, Any]],
        extra_frame_id: uuid.UUID | None = None,
    ) -> list[uuid.UUID]:
        ids: list[uuid.UUID] = []
        if extra_frame_id is not None:
            ids.append(extra_frame_id)
        for v in violations:
            fid = self._parse_uuid_safe(v.get("frame_id"))
            if fid is not None:
                ids.append(fid)
        return list(dict.fromkeys(ids))

    async def _sanitize_violation_frames(
        self,
        project_id: uuid.UUID,
        violations: list[dict[str, Any]],
        *,
        fallback_frame_ids: dict[tuple[str | None, str | None], str | None] | None = None,
    ) -> list[uuid.UUID]:
        """Verify that violation frame_id references still exist in camera_frame_analyses
        for this project so assigning alert.trigger_frame_id can never raise ForeignKeyViolationError."""
        candidate_ids = self._collect_violation_frame_ids(violations)
        if fallback_frame_ids:
            for raw_fb in fallback_frame_ids.values():
                fb_uid = self._parse_uuid_safe(raw_fb)
                if fb_uid is not None and fb_uid not in candidate_ids:
                    candidate_ids.append(fb_uid)

        existing_ids = (
            await self._monitoring_repo.get_existing_frame_ids_for_project(
                project_id, candidate_ids
            )
            if candidate_ids
            else set()
        )

        valid_ids: list[uuid.UUID] = []
        seen: set[uuid.UUID] = set()
        for v in violations:
            raw_fid = v.get("frame_id")
            fid = self._parse_uuid_safe(raw_fid)
            if fid is not None and fid in existing_ids:
                if fid not in seen:
                    seen.add(fid)
                    valid_ids.append(fid)
                continue

            replacement_uid: uuid.UUID | None = None
            if fallback_frame_ids:
                key = (v.get("type"), v.get("schedule_id"))
                fb_uid = self._parse_uuid_safe(fallback_frame_ids.get(key))
                if fb_uid is not None and fb_uid in existing_ids:
                    replacement_uid = fb_uid

            if replacement_uid is not None:
                v["frame_id"] = str(replacement_uid)
                if replacement_uid not in seen:
                    seen.add(replacement_uid)
                    valid_ids.append(replacement_uid)
            elif raw_fid is not None:
                v["frame_id"] = None

        return valid_ids

    def _apply_summary_to_alert(self, alert: Alert, summary: dict) -> None:
        alert.severity = summary["severity"]
        alert.trigger_type = summary["trigger_type"]
        alert.schedule_id = self._parse_uuid_safe(summary.get("schedule_id"))
        alert.trigger_frame_id = self._parse_uuid_safe(summary.get("frame_id"))
        alert.escalate_at = self._parse_dt_safe(summary.get("escalate_at"))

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

    async def _check_project_member_permission(self, project_id: uuid.UUID, user: User) -> None:
        if "admin" in user.roles:
            return
        project = await self._project_repo.get_by_id(project_id)
        if not project:
            raise ProjectNotFoundException(project_id)
        assignment = await self._project_repo.get_assignment(project_id, user.id)
        if not has_project_access(
            user.roles,
            is_creator=(project.creator_id == user.id),
            assignment_role=assignment.role_in_project if assignment else None,
        ):
            raise ForbiddenException("Вы не назначены на данный объект строительства")

    async def sync_violations(
        self,
        project_id: uuid.UUID,
        requests: Sequence[AlertTriggerRequest | ViolationCandidate],
        *,
        preserve_existing_yellow: bool = False,
        commit: bool = True,
    ) -> Alert | None:
        # Lock project row to serialize open-alert mutations and protect uq_open_alert_per_project
        project = await self._project_repo.get_by_id(project_id, for_update=True)
        if not project:
            raise ProjectNotFoundException(project_id)

        now = datetime.now(timezone.utc)
        new_violations = [self._build_violation(r, now) for r in requests]
        current = await self._repo.get_open_alert_by_project(project_id)

        if not new_violations:
            if preserve_existing_yellow:
                if commit:
                    await self._session.commit()
                return current
            if current and current.severity == "YELLOW":
                current.status = "RESOLVED"
                current.resolved_at = now
                await recalculate_project_alert_level(
                    self._repo, project, exclude_alert_id=current.id
                )
            elif current and current.severity == "RED":
                old_violations = [dict(v) for v in (current.details or {}).get("violations", [])]
                kept_red = reconcile_violations(old_violations, [])
                if kept_red:
                    await self._sanitize_violation_frames(project_id, kept_red)
                    summary = aggregate_summary(kept_red)
                    current.details = {**(current.details or {}), "violations": kept_red}
                    flag_modified(current, "details")
                    self._apply_summary_to_alert(current, summary)
            if commit:
                await self._session.commit()
            return current

        if current is None:
            valid_frame_ids = await self._sanitize_violation_frames(
                project_id, new_violations
            )
            summary = aggregate_summary(new_violations)
            alert_details: dict = {"violations": new_violations}
            if project.current_special_status in ("PURPLE", "ORANGE"):
                alert_details["recorded_during_special_status"] = project.current_special_status

            alert = Alert(
                project_id=project_id,
                schedule_id=self._parse_uuid_safe(summary.get("schedule_id")),
                severity=summary["severity"],
                trigger_type=summary["trigger_type"],
                status="OPEN",
                triggered_at=now,
                escalate_at=self._parse_dt_safe(summary.get("escalate_at")),
                trigger_frame_id=self._parse_uuid_safe(summary.get("frame_id")),
                details=alert_details,
            )
            self._repo.add(alert)
            if valid_frame_ids:
                await self._monitoring_repo.mark_frames_saved_for_report(
                    project_id, valid_frame_ids
                )

            if project.current_special_status not in ("PURPLE", "ORANGE"):
                if summary["severity"] == "RED":
                    project.current_alert_level = "RED"
                elif project.current_alert_level != "RED":
                    project.current_alert_level = "YELLOW"
                    if not project.yellow_alert_started_at:
                        project.yellow_alert_started_at = now

            if commit:
                await self._session.commit()
            else:
                await self._session.flush()
            return alert

        old_violations = [dict(v) for v in (current.details or {}).get("violations", [])]
        fallback_frame_ids = {
            (v.get("type"), v.get("schedule_id")): v.get("frame_id")
            for v in new_violations
            if v.get("frame_id")
        }
        merged = reconcile_violations(
            old_violations,
            new_violations,
            preserve_existing_yellow=preserve_existing_yellow,
        )
        valid_frame_ids = await self._sanitize_violation_frames(
            project_id, merged, fallback_frame_ids=fallback_frame_ids
        )
        summary = aggregate_summary(merged)

        current.details = {**(current.details or {}), "violations": merged}
        flag_modified(current, "details")
        self._apply_summary_to_alert(current, summary)
        if valid_frame_ids:
            await self._monitoring_repo.mark_frames_saved_for_report(
                project_id, valid_frame_ids
            )

        if project.current_special_status not in ("PURPLE", "ORANGE"):
            await self._session.flush()
            await recalculate_project_alert_level(self._repo, project)

        if commit:
            await self._session.commit()
        return current

    async def check_and_escalate_alerts(self) -> list[uuid.UUID]:
        now = datetime.now(timezone.utc)
        candidates = await self._repo.get_alerts_ready_to_escalate(now)
        candidate_refs = [(c.project_id, c.id) for c in candidates]
        escalated_ids: list[uuid.UUID] = []

        for project_id, alert_id in candidate_refs:
            try:
                # Enforce consistent lock order Project -> Alert to prevent AB-BA deadlocks and lost updates
                project = await self._project_repo.get_by_id(project_id, for_update=True)
                alert = await self._repo.get_alert_by_id(alert_id, for_update=True)
                if (
                    not project
                    or project.status != "ACTIVE"
                    or project.current_special_status in ("PURPLE", "ORANGE")
                    or not alert
                    or alert.status != "OPEN"
                    or (alert.details or {}).get("recorded_during_special_status")
                    in ("PURPLE", "ORANGE")
                ):
                    await self._session.rollback()
                    continue

                violations = [dict(v) for v in (alert.details or {}).get("violations", [])]
                if not violations:
                    await self._session.rollback()
                    continue

                changed = False
                for v in violations:
                    if v.get("severity") != "YELLOW":
                        continue
                    esc_at = self._parse_dt_safe(v.get("escalate_at"))
                    if esc_at is None or esc_at > now:
                        continue
                    v["severity"] = "RED"
                    v["escalate_at"] = None
                    v["yellow_escalated_at"] = now.isoformat()
                    changed = True

                if not changed:
                    await self._session.rollback()
                    continue

                valid_frame_ids = await self._sanitize_violation_frames(
                    project_id, violations
                )
                summary = aggregate_summary(violations)
                alert.details = {**(alert.details or {}), "violations": violations}
                flag_modified(alert, "details")
                self._apply_summary_to_alert(alert, summary)
                alert.yellow_escalated_to_red_at = now
                if valid_frame_ids:
                    await self._monitoring_repo.mark_frames_saved_for_report(
                        project_id, valid_frame_ids
                    )

                if project and project.current_special_status not in ("PURPLE", "ORANGE"):
                    project.current_alert_level = "RED"

                self._repo.add(
                    AuditTrail(
                        project_id=alert.project_id,
                        action_type="YELLOW_ESCALATED_TO_RED",
                        new_values={
                            "alert_id": str(alert.id),
                            "escalated_at": now.isoformat(),
                            "violations": [
                                {"type": v.get("type"), "severity": v.get("severity")}
                                for v in violations
                            ],
                        },
                    )
                )
                await self._session.commit()
                escalated_ids.append(alert.id)
            except Exception:
                await self._session.rollback()
                logger.exception(
                    "Failed to escalate alert %s for project %s", alert_id, project_id
                )

        return escalated_ids

    async def resolve_alert(
        self,
        alert_id: uuid.UUID,
        current_user: User,
        data: AlertResolveRequest,
    ) -> Alert:
        initial = await self._repo.get_alert_by_id(alert_id)
        if not initial:
            raise EntityNotFoundException("Алерт не найден")

        await self._check_engineer_permission(initial.project_id, current_user)

        # Enforce consistent lock order Project -> Alert to prevent AB-BA deadlocks with sync_violations
        project = await self._project_repo.get_by_id(initial.project_id, for_update=True)
        if not project:
            raise ProjectNotFoundException(initial.project_id)

        alert = await self._repo.get_alert_by_id(alert_id, for_update=True)
        if not alert:
            raise EntityNotFoundException("Алерт не найден")

        if alert.status != "OPEN":
            raise DomainException("Алерт уже закрыт")

        if data.action_taken not in ("FALSE_ALARM", "PURPLE_STATUS", "ORANGE_STATUS"):
            raise DomainException(
                f"Недопустимое действие обработки алерта: {data.action_taken}",
                status_code=400,
            )

        now = datetime.now(timezone.utc)
        target_deadline_utc: datetime | None = None
        if data.action_taken in ("PURPLE_STATUS", "ORANGE_STATUS"):
            if not data.target_deadline:
                raise DomainException(
                    "Для специального статуса необходимо указать дедлайн (target_deadline)"
                )
            target_deadline_utc = ensure_utc(data.target_deadline)
            if target_deadline_utc is None or target_deadline_utc <= now:
                raise DomainException(
                    "Дедлайн специального статуса (target_deadline) должен быть в будущем",
                    status_code=400,
                )

        requested_evidence_ids = list(dict.fromkeys(data.evidence_frame_ids or []))
        if requested_evidence_ids:
            existing_ids = await self._monitoring_repo.get_existing_frame_ids_for_project(
                project.id, requested_evidence_ids
            )
            if len(existing_ids) != len(requested_evidence_ids):
                raise DomainException(
                    "Один или несколько указанных кадров-улик не найдены или не принадлежат данному объекту",
                    status_code=400,
                )

        auto_frame_ids = self._collect_violation_frame_ids(
            (alert.details or {}).get("violations", []),
            extra_frame_id=alert.trigger_frame_id,
        )
        valid_auto_frame_ids = (
            await self._monitoring_repo.get_existing_frame_ids_for_project(
                project.id, auto_frame_ids
            )
            if auto_frame_ids
            else set()
        )
        evidence_ids = list(
            dict.fromkeys(
                [
                    *requested_evidence_ids,
                    *(fid for fid in auto_frame_ids if fid in valid_auto_frame_ids),
                ]
            )
        )

        if evidence_ids:
            await self._monitoring_repo.mark_frames_saved_for_report(
                project.id, evidence_ids
            )

        resolution = AlertResolution(
            alert_id=alert.id,
            engineer_id=current_user.id,
            action_taken=data.action_taken,
            engineer_comment=data.engineer_comment,
            evidence_frame_ids=evidence_ids or None,
            resolved_at=now,
        )
        self._repo.add(resolution)

        alert.status = "RESOLVED"
        alert.resolved_at = now

        if data.action_taken == "FALSE_ALARM":
            await recalculate_project_alert_level(
                self._repo, project, exclude_alert_id=alert.id
            )
        elif data.action_taken in ("PURPLE_STATUS", "ORANGE_STATUS"):
            status_type = "PURPLE" if data.action_taken == "PURPLE_STATUS" else "ORANGE"
            if target_deadline_utc is None:
                raise DomainException(
                    "Для специального статуса необходимо указать дедлайн (target_deadline)"
                )
            await self._special_status_service.activate_special_status(
                project=project,
                alert_id=alert.id,
                status_type=status_type,
                current_user=current_user,
                target_deadline=target_deadline_utc,
                reason_comment=data.engineer_comment,
                now=now,
            )

        self._repo.add(
            AuditTrail(
                project_id=project.id,
                user_id=current_user.id,
                action_type="ALERT_RESOLVED",
                new_values={
                    "alert_id": str(alert.id),
                    "action_taken": data.action_taken,
                    "comment": data.engineer_comment,
                },
            )
        )
        await self._session.commit()
        return alert

    async def list_alerts(
        self,
        current_user: User,
        project_id: uuid.UUID | None = None,
        severity: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Alert]:
        if "admin" not in current_user.roles:
            if not project_id:
                raise DomainException(
                    message="Параметр project_id обязателен для сотрудников объекта",
                    status_code=400,
                )
            await self._check_project_member_permission(project_id, current_user)

        return list(
            await self._repo.list_alerts(
                project_id=project_id,
                severity=severity,
                status=status,
                limit=limit,
                offset=offset,
            )
        )

    async def get_active_alert(self, project_id: uuid.UUID, current_user: User) -> Alert | None:
        await self._check_project_member_permission(project_id, current_user)
        return await self._repo.get_open_alert_by_project(project_id)
