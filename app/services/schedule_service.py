import logging
import uuid
from datetime import datetime, timedelta, timezone
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    DomainException,
    InvalidProjectStatusException,
    ProjectNotFoundException,
    ScheduleNotFoundException,
    TemplatesNotFoundException,
)
from app.core.utils import ensure_utc
from app.db.models import (
    AuditTrail,
    ProjectSchedule,
    StageEquipmentRequirement,
)
from app.repositories.schedule_repo import ScheduleRepository
from app.schemas import (
    CascadeShiftResponse,
    ScheduleResponse,
    ScheduleStatusEnum,
    StageEquipmentRequirementResponse,
    StageSyncItem,
)

logger = logging.getLogger("schedule_service")


class ScheduleService:
    def __init__(
        self,
        session: AsyncSession,
        schedule_repo: ScheduleRepository | None = None,
    ) -> None:
        self._session = session
        self._repo = schedule_repo or ScheduleRepository(session)

    async def apply_template(self, project_id: uuid.UUID, start_date: datetime) -> int:
        project = await self._repo.get_project_by_id(project_id, for_update=True)
        if not project:
            raise ProjectNotFoundException(project_id)

        if project.schedule_status != "DRAFT":
            raise InvalidProjectStatusException("Шаблон можно применить только к проекту в статусе DRAFT")

        templates = await self._repo.get_templates_by_type_id(project.type_id)
        if not templates:
            raise TemplatesNotFoundException("В справочнике нет этапов для данного типа стройки")

        await self._repo.delete_schedules_by_project_id(project_id)

        current_start = ensure_utc(start_date)
        created_count = 0

        for tmpl in templates:
            duration = timedelta(days=tmpl.default_duration_days)
            current_end = current_start + duration

            schedule = ProjectSchedule(
                project_id=project_id,
                stage_name=tmpl.stage_name,
                substage_name=tmpl.substage_name,
                sequence_order=tmpl.sequence_order,
                base_start_date=current_start,
                base_end_date=current_end,
                phantom_start_date=current_start,
                phantom_end_date=current_end,
                status=ScheduleStatusEnum.PLANNED.value,
                is_critical_path=tmpl.is_critical_path,
                allowed_equipment=tmpl.allowed_equipment,
                alerts_and_risks=tmpl.alerts_and_risks,
            )
            self._repo.add(schedule)
            await self._session.flush()

            if tmpl.default_equipment:
                for eq_item in tmpl.default_equipment:
                    req = StageEquipmentRequirement(
                        schedule_id=schedule.id,
                        equipment_type=eq_item.get("equipment_type_code", eq_item.get("code")),
                        required_count=eq_item.get("default_count", eq_item.get("count", 1)),
                    )
                    self._repo.add(req)

            current_start = current_end
            created_count += 1

        await self._session.commit()
        return created_count

    async def get_schedules(self, project_id: uuid.UUID) -> list[ScheduleResponse]:
        project = await self._repo.get_project_by_id(project_id)
        if not project:
            raise ProjectNotFoundException(project_id)

        db_schedules = await self._repo.get_schedules_by_project_id(project_id)

        result: list[ScheduleResponse] = []
        for s in db_schedules:
            req_list = [
                StageEquipmentRequirementResponse(
                    id=r.id,
                    schedule_id=r.schedule_id,
                    equipment_type=r.equipment_type,
                    required_count=r.required_count,
                    is_required=True,
                )
                for r in s.equipment_requirements
            ]

            for item_str in (s.allowed_equipment or []):
                if ":" in item_str:
                    code, cnt_str = item_str.split(":", 1)
                    count = int(cnt_str) if cnt_str.isdigit() else 1
                else:
                    code = item_str
                    count = 1
                if not any(r.equipment_type == code for r in req_list):
                    req_list.append(
                        StageEquipmentRequirementResponse(
                            id=uuid.uuid5(s.id, code),
                            schedule_id=s.id,
                            equipment_type=code,
                            required_count=count,
                            is_required=False,
                        )
                    )

            dto = ScheduleResponse(
                id=s.id,
                project_id=s.project_id,
                stage_name=s.stage_name,
                substage_name=s.substage_name,
                sequence_order=s.sequence_order,
                base_start_date=s.base_start_date,
                base_end_date=s.base_end_date,
                phantom_start_date=s.phantom_start_date,
                phantom_end_date=s.phantom_end_date,
                actual_start_date=s.actual_start_date,
                actual_end_date=s.actual_end_date,
                status=s.status,
                is_critical_path=s.is_critical_path,
                allowed_equipment=s.allowed_equipment,
                alerts_and_risks=s.alerts_and_risks,
                equipment_requirements=req_list,
            )
            result.append(dto)

        return result

    @staticmethod
    def _apply_stage_transitions(
        schedules: list[ProjectSchedule],
        current_now: datetime,
        *,
        dry_run: bool = False,
    ) -> bool:
        changed = False
        has_unfinished_previous = False

        for s in schedules:
            status = s.status
            if status == ScheduleStatusEnum.COMPLETED.value:
                continue

            start_dt = ensure_utc(s.base_start_date)
            end_dt = ensure_utc(s.base_end_date)

            # Never auto-start a subsequent PLANNED stage while an earlier stage is still
            # uncompleted (e.g. DELAYED or IN_PROGRESS), so manual start is never blocked.
            if (
                not has_unfinished_previous
                and status == ScheduleStatusEnum.PLANNED.value
                and start_dt is not None
                and current_now >= start_dt
            ):
                status = ScheduleStatusEnum.IN_PROGRESS.value
                if not dry_run:
                    s.status = status
                    s.actual_start_date = current_now
                changed = True

            if (
                status == ScheduleStatusEnum.IN_PROGRESS.value
                and end_dt is not None
                and current_now > end_dt
            ):
                status = ScheduleStatusEnum.DELAYED.value
                if not dry_run:
                    s.status = status
                changed = True

            has_unfinished_previous = True

        return changed

    async def sync_stage_statuses(
        self,
        project_id: uuid.UUID,
        now: datetime | None = None,
        *,
        commit: bool = True,
    ) -> list[ProjectSchedule]:
        current_now = ensure_utc(now) or datetime.now(timezone.utc)

        if not commit:
            schedules = await self._repo.get_schedules_by_project_id(project_id)
            self._apply_stage_transitions(schedules, current_now)
            return schedules

        # Fast-path read without acquiring FOR UPDATE on the 99% no-op ticks
        status_pair = await self._repo.get_project_status(project_id)
        if status_pair is None or status_pair != ("ACTIVE", "ACTIVE"):
            return []

        schedules = await self._repo.get_schedules_by_project_id(project_id)
        if not self._apply_stage_transitions(schedules, current_now, dry_run=True):
            return schedules

        # Transition is due: lock Project row, re-verify status & schedules, and commit
        # (always ending the transaction so FOR UPDATE lock is never left dangling).
        locked_status = await self._repo.lock_project_status(project_id)
        if locked_status is None or locked_status != ("ACTIVE", "ACTIVE"):
            await self._session.rollback()
            return []

        schedules = await self._repo.get_schedules_by_project_id(
            project_id, populate_existing=True
        )
        self._apply_stage_transitions(schedules, current_now)
        await self._session.commit()
        return schedules

    async def sync_all_active_projects_stages(self) -> None:
        project_ids = await self._repo.get_active_project_ids()
        for pid in project_ids:
            try:
                await self.sync_stage_statuses(pid)
            except Exception:
                await self._session.rollback()
                logger.exception("Failed to sync stage statuses for project %s", pid)

    async def start_stage_manually(
        self,
        project_id: uuid.UUID,
        schedule_id: uuid.UUID,
        user_id: uuid.UUID | None = None,
    ) -> ProjectSchedule:
        project = await self._repo.get_project_by_id(project_id, for_update=True)
        if not project:
            raise ProjectNotFoundException(project_id)

        if project.schedule_status != "ACTIVE":
            raise InvalidProjectStatusException(
                "Ручной старт этапа доступен только для утвержденного графика (ACTIVE)"
            )

        target_schedule = await self._repo.get_schedule_by_id(schedule_id)
        if not target_schedule or target_schedule.project_id != project_id:
            raise ScheduleNotFoundException(schedule_id)

        if target_schedule.status == ScheduleStatusEnum.COMPLETED.value:
            raise InvalidProjectStatusException(
                "Невозможно повторно запустить уже завершенный этап"
            )
        if target_schedule.status == ScheduleStatusEnum.IN_PROGRESS.value:
            raise InvalidProjectStatusException("Этап уже находится в работе")
        if target_schedule.status == ScheduleStatusEnum.DELAYED.value:
            raise InvalidProjectStatusException(
                "Этап уже запущен и находится в статусе просрочки (DELAYED)"
            )

        now = datetime.now(timezone.utc)
        schedules = await self._repo.get_schedules_by_project_id(target_schedule.project_id)

        for s in schedules:
            if s.sequence_order < target_schedule.sequence_order and s.status != ScheduleStatusEnum.COMPLETED.value:
                s.status = ScheduleStatusEnum.COMPLETED.value
                s.actual_end_date = now
                audit_prev = AuditTrail(
                    project_id=s.project_id,
                    user_id=user_id,
                    action_type="STAGE_AUTO_COMPLETED_ON_NEXT_START",
                    new_values={
                        "schedule_id": str(s.id),
                        "substage_name": s.substage_name,
                        "reason": f"Автоматически завершен при ручном старте этапа #{target_schedule.sequence_order}",
                    },
                )
                self._repo.add(audit_prev)

        target_schedule.status = ScheduleStatusEnum.IN_PROGRESS.value
        target_schedule.actual_start_date = now

        audit = AuditTrail(
            project_id=target_schedule.project_id,
            user_id=user_id,
            action_type="STAGE_STARTED_MANUALLY",
            new_values={"schedule_id": str(target_schedule.id), "started_at": now.isoformat()},
        )
        self._repo.add(audit)
        await self._session.commit()
        return target_schedule

    @staticmethod
    def _merge_allowed_equipment(item: StageSyncItem) -> list[str]:
        allowed_map: dict[str, str] = {}
        for raw in item.allowed_equipment or []:
            entry = raw.strip()
            if not entry:
                continue
            if ":" in entry:
                code_part, cnt_part = entry.split(":", 1)
                code = code_part.strip().lower()
                count = int(cnt_part.strip()) if cnt_part.strip().isdigit() else 1
                if code:
                    allowed_map[code] = f"{code}:{count}" if count > 1 else code
            else:
                code = entry.lower()
                allowed_map[code] = code

        required_codes: set[str] = set()
        for eq in item.equipment_requirements:
            code = eq.equipment_type.strip().lower()
            if eq.is_required:
                required_codes.add(code)
                allowed_map.pop(code, None)
            elif code not in required_codes:
                allowed_map[code] = (
                    f"{code}:{eq.required_count}" if eq.required_count > 1 else code
                )

        return list(allowed_map.values())

    async def bulk_sync(self, project_id: uuid.UUID, stages_data: list[StageSyncItem]) -> None:
        project = await self._repo.get_project_by_id(project_id, for_update=True)
        if not project:
            raise ProjectNotFoundException(project_id)

        if project.schedule_status != "DRAFT":
            raise InvalidProjectStatusException("Редактировать график можно только в статусе DRAFT")

        seen_orders: set[int] = set()
        seen_ids: set[uuid.UUID] = set()
        required_equipment_codes: set[str] = set()

        for item in stages_data:
            if item.sequence_order in seen_orders:
                raise DomainException(
                    f"Дублирующийся порядковый номер этапа: {item.sequence_order}",
                    status_code=400,
                )
            seen_orders.add(item.sequence_order)

            if item.id is not None:
                if item.id in seen_ids:
                    raise DomainException(
                        f"Дублирующийся идентификатор этапа в запросе: {item.id}",
                        status_code=400,
                    )
                seen_ids.add(item.id)

            start_dt = ensure_utc(item.base_start_date)
            end_dt = ensure_utc(item.base_end_date)
            if end_dt <= start_dt:
                raise DomainException(
                    "Дата окончания этапа (base_end_date) должна быть позже даты начала (base_start_date)",
                    status_code=400,
                )

            for eq in item.equipment_requirements:
                if eq.is_required:
                    required_equipment_codes.add(eq.equipment_type.strip().lower())

        if required_equipment_codes:
            existing_codes = await self._repo.get_existing_equipment_type_codes(
                required_equipment_codes
            )
            missing_codes = sorted(required_equipment_codes - existing_codes)
            if missing_codes:
                raise DomainException(
                    f"Неизвестные типы техники: {', '.join(missing_codes)}",
                    status_code=400,
                )

        existing_schedules = await self._repo.get_schedules_by_project_id(project_id)
        existing_by_id = {s.id: s for s in existing_schedules}

        for item_id in seen_ids:
            if item_id not in existing_by_id:
                raise ScheduleNotFoundException(item_id)

        omitted_ids = [s.id for s in existing_schedules if s.id not in seen_ids]
        if omitted_ids:
            await self._repo.delete_schedules_by_ids(project_id, omitted_ids)

        for item in stages_data:
            allowed_types = self._merge_allowed_equipment(item)
            start_dt = ensure_utc(item.base_start_date)
            end_dt = ensure_utc(item.base_end_date)

            if item.id:
                schedule = existing_by_id[item.id]
                schedule.stage_name = item.stage_name
                schedule.substage_name = item.substage_name
                schedule.sequence_order = item.sequence_order
                schedule.base_start_date = start_dt
                schedule.base_end_date = end_dt
                schedule.phantom_start_date = start_dt
                schedule.phantom_end_date = end_dt
                schedule.is_critical_path = item.is_critical_path
                schedule.allowed_equipment = allowed_types
            else:
                schedule = ProjectSchedule(
                    project_id=project_id,
                    stage_name=item.stage_name,
                    substage_name=item.substage_name,
                    sequence_order=item.sequence_order,
                    base_start_date=start_dt,
                    base_end_date=end_dt,
                    phantom_start_date=start_dt,
                    phantom_end_date=end_dt,
                    status=ScheduleStatusEnum.PLANNED.value,
                    is_critical_path=item.is_critical_path,
                    allowed_equipment=allowed_types,
                )
                self._repo.add(schedule)
                await self._session.flush()

            await self._repo.delete_equipment_by_schedule_id(schedule.id)
            seen_req_codes: set[str] = set()
            for eq in item.equipment_requirements:
                if eq.is_required:
                    code = eq.equipment_type.strip().lower()
                    if code in seen_req_codes:
                        continue
                    seen_req_codes.add(code)
                    self._repo.add(
                        StageEquipmentRequirement(
                            schedule_id=schedule.id,
                            equipment_type=code,
                            required_count=eq.required_count,
                        )
                    )

        await self._session.commit()

    async def confirm_schedule(self, project_id: uuid.UUID) -> None:
        project = await self._repo.get_project_by_id(project_id, for_update=True)
        if not project:
            raise ProjectNotFoundException(project_id)

        if project.schedule_status != "DRAFT":
            raise InvalidProjectStatusException("График уже утвержден и не находится в статусе DRAFT")

        schedules = await self._repo.get_schedules_by_project_id(project_id)
        if not schedules:
            raise InvalidProjectStatusException("Невозможно утвердить пустой график без этапов")

        project.schedule_status = "ACTIVE"
        project.status = "ACTIVE"
        await self._session.commit()

    async def complete_stage_early(
        self,
        project_id: uuid.UUID,
        schedule_id: uuid.UUID,
        actual_end_date: datetime,
        foreman_comment: str,
        user_id: uuid.UUID | None = None,
    ) -> ProjectSchedule:
        project = await self._repo.get_project_by_id(project_id, for_update=True)
        if not project:
            raise ProjectNotFoundException(project_id)

        if project.schedule_status != "ACTIVE":
            raise InvalidProjectStatusException(
                "Досрочное завершение этапа доступно только для утвержденного графика (ACTIVE)"
            )

        schedule = await self._repo.get_schedule_by_id(schedule_id)
        if not schedule or schedule.project_id != project_id:
            raise ScheduleNotFoundException(schedule_id)

        if schedule.status == ScheduleStatusEnum.COMPLETED.value:
            raise InvalidProjectStatusException("Этап уже завершен")

        schedule.status = ScheduleStatusEnum.COMPLETED.value
        schedule.actual_end_date = ensure_utc(actual_end_date)

        audit = AuditTrail(
            project_id=schedule.project_id,
            user_id=user_id,
            action_type="STAGE_COMPLETED_EARLY",
            new_values={
                "schedule_id": str(schedule.id),
                "substage_name": schedule.substage_name,
                "actual_end_date": schedule.actual_end_date.isoformat(),
                "comment": foreman_comment,
            },
        )
        self._repo.add(audit)
        await self._session.flush()

        all_schedules = await self._repo.get_schedules_by_project_id(project_id)
        if (
            all_schedules
            and all(s.status == ScheduleStatusEnum.COMPLETED.value for s in all_schedules)
            and project.status != "COMPLETED"
        ):
            completed_at = datetime.now(timezone.utc)
            project.status = "COMPLETED"
            open_alerts = await self._repo.get_open_alerts_by_project(
                project.id, for_update=True
            )
            resolved_yellow = False
            for open_alert in open_alerts:
                if open_alert.severity == "YELLOW":
                    open_alert.status = "RESOLVED"
                    open_alert.resolved_at = completed_at
                    resolved_yellow = True
            if resolved_yellow:
                remaining = [a for a in open_alerts if a.status == "OPEN"]
                if any(a.severity == "RED" for a in remaining):
                    project.current_alert_level = "RED"
                else:
                    project.current_alert_level = "GREEN"
                    project.yellow_alert_started_at = None

            self._repo.add(
                AuditTrail(
                    project_id=project.id,
                    user_id=user_id,
                    action_type="PROJECT_COMPLETED",
                    new_values={"completed_at": completed_at.isoformat()},
                )
            )

        await self._session.commit()
        return schedule

    async def cascade_shift(
        self,
        project_id: uuid.UUID,
        from_schedule_id: uuid.UUID,
        shift_days: int,
        target_timeline: str,
        reason_comment: str,
        document_reference: str | None,
        close_special_status: bool,
        user_id: uuid.UUID | None,
    ) -> CascadeShiftResponse:
        # Enforce consistent lock order Project -> SpecialStatusWindow
        project = await self._repo.get_project_by_id(project_id, for_update=True)
        if not project:
            raise ProjectNotFoundException(project_id)

        if project.schedule_status != "ACTIVE":
            raise InvalidProjectStatusException(
                "Каскадный сдвиг доступен только для утвержденного графика (ACTIVE)"
            )

        pivot_stage = await self._repo.get_schedule_by_id(from_schedule_id)
        if not pivot_stage or pivot_stage.project_id != project_id:
            raise ScheduleNotFoundException(from_schedule_id)

        stages_to_shift = await self._repo.get_uncompleted_subsequent_stages(
            project_id=project_id, min_sequence=pivot_stage.sequence_order
        )
        if not stages_to_shift:
            raise InvalidProjectStatusException("Нет незавершенных этапов для сдвига")

        shift_delta = timedelta(days=shift_days)
        now = datetime.now(timezone.utc)

        for stage in stages_to_shift:
            if target_timeline == "BASE":
                stage.base_start_date += shift_delta
                stage.base_end_date += shift_delta
                stage.phantom_start_date = stage.base_start_date
                stage.phantom_end_date = stage.base_end_date
                if ensure_utc(stage.base_start_date) > now:
                    if stage.status in (
                        ScheduleStatusEnum.IN_PROGRESS.value,
                        ScheduleStatusEnum.DELAYED.value,
                    ):
                        stage.status = ScheduleStatusEnum.PLANNED.value
                        stage.actual_start_date = None
                elif (
                    stage.status == ScheduleStatusEnum.DELAYED.value
                    and ensure_utc(stage.base_end_date) >= now
                ):
                    stage.status = ScheduleStatusEnum.IN_PROGRESS.value
            else:
                base_start = stage.phantom_start_date or stage.base_start_date
                base_end = stage.phantom_end_date or stage.base_end_date
                stage.phantom_start_date = base_start + shift_delta
                stage.phantom_end_date = base_end + shift_delta

        if close_special_status:
            project.current_special_status = "NONE"
            open_alerts = await self._repo.get_open_alerts_by_project(
                project_id, for_update=True
            )
            for open_alert in open_alerts:
                if (open_alert.details or {}).get("recorded_during_special_status") in (
                    "PURPLE",
                    "ORANGE",
                ):
                    open_alert.status = "RESOLVED"
                    open_alert.resolved_at = now

            remaining_alerts = [a for a in open_alerts if a.status == "OPEN"]
            if any(a.severity == "RED" for a in remaining_alerts):
                project.current_alert_level = "RED"
            elif any(a.severity == "YELLOW" for a in remaining_alerts):
                project.current_alert_level = "YELLOW"
                if project.yellow_alert_started_at is None:
                    yellow_times = [
                        ensure_utc(a.triggered_at)
                        for a in remaining_alerts
                        if a.severity == "YELLOW" and a.triggered_at is not None
                    ]
                    project.yellow_alert_started_at = (
                        min(yellow_times) if yellow_times else now
                    )
            else:
                project.current_alert_level = "GREEN"
                project.yellow_alert_started_at = None

            active_window = await self._repo.get_active_special_window(
                project_id, for_update=True
            )
            if active_window:
                active_window.actual_end_time = now
                active_window.close_comment = (
                    f"Сдвиг сроков выполнен на {shift_days} дн. Документ: {document_reference or 'б/н'}"
                )

        if target_timeline == "BASE":
            await self._session.flush()
            await self.sync_stage_statuses(project_id, now=now, commit=False)

        last_stage = stages_to_shift[-1]
        audit = AuditTrail(
            project_id=project_id,
            user_id=user_id,
            action_type="CASCADE_SHIFT",
            old_values={"shift_days": 0},
            new_values={
                "shift_days": shift_days,
                "target_timeline": target_timeline,
                "reason": reason_comment,
                "document": document_reference,
            },
        )
        self._repo.add(audit)
        await self._session.commit()

        if target_timeline == "BASE":
            new_end = last_stage.base_end_date
        else:
            new_end = last_stage.phantom_end_date or last_stage.base_end_date
        old_end = new_end - shift_delta

        return CascadeShiftResponse(
            shifted_stages_count=len(stages_to_shift),
            old_estimated_completion=old_end,
            new_estimated_completion=new_end,
            audit_trail_id=audit.id,
        )
