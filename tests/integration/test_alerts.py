from datetime import datetime, timedelta, timezone
import uuid

import pytest

from app.core.exceptions import ProjectNotFoundException
from app.db.models import Project, ProjectAssignment, ProjectType
from app.schemas import AlertTriggerRequest
from app.services.alert_service import AlertService
from tests.conftest import auth_headers_for


async def _create_active_project(db_session, admin_id: uuid.UUID, engineer_id: uuid.UUID):
    ptype = ProjectType(
        code=f"alert_type_{uuid.uuid4().hex[:6]}",
        name="Поликлиника",
        description="Alert test type",
    )
    db_session.add(ptype)
    await db_session.flush()

    project = Project(
        name="Clinic #4",
        address="Lenina 42",
        type_id=ptype.id,
        creator_id=admin_id,
        status="ACTIVE",
        schedule_status="ACTIVE",
    )
    db_session.add(project)
    await db_session.flush()

    db_session.add(
        ProjectAssignment(
            project_id=project.id, user_id=engineer_id, role_in_project="engineer"
        )
    )
    await db_session.flush()
    return project


@pytest.mark.integration
async def test_alert_escalation_preserves_red_and_false_alarm_resets_green(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    engineer = await make_user(roles=["engineer"])
    project = await _create_active_project(db_session, admin.id, engineer.id)

    service = AlertService(db_session)

    # 1. Create a YELLOW alert with immediate escalation deadline (0 hours)
    alert = await service.sync_violations(
        project.id,
        [
            AlertTriggerRequest(
                project_id=project.id,
                severity="YELLOW",
                trigger_type="EQUIPMENT_DEFICIT",
                escalation_hours=0,
                details={"message": "Не хватает экскаватора"},
            )
        ],
    )
    assert alert is not None
    assert alert.severity == "YELLOW"
    original_escalate_at = alert.escalate_at

    # Repeated sync_violations for the same YELLOW violation must NOT push escalate_at forward
    resynced = await service.sync_violations(
        project.id,
        [
            AlertTriggerRequest(
                project_id=project.id,
                severity="YELLOW",
                trigger_type="EQUIPMENT_DEFICIT",
                escalation_hours=48,
                details={"message": "Всё ещё не хватает экскаватора"},
            )
        ],
    )
    assert resynced is not None
    assert resynced.escalate_at == original_escalate_at

    # 2. Escalate expired YELLOW -> RED (must persist RED inside JSONB details in PostgreSQL!)
    escalated = await service.check_and_escalate_alerts()
    assert alert.id in escalated
    await db_session.refresh(alert)
    await db_session.refresh(project)
    assert alert.severity == "RED"
    assert project.current_alert_level == "RED"
    persisted_deficit = next(
        v for v in alert.details["violations"] if v["type"] == "EQUIPMENT_DEFICIT"
    )
    assert persisted_deficit["severity"] == "RED"
    assert persisted_deficit["escalate_at"] is None

    # 3. Next interval reports ONLY a different YELLOW violation -> RED must NOT downgrade!
    updated = await service.sync_violations(
        project.id,
        [
            AlertTriggerRequest(
                project_id=project.id,
                severity="YELLOW",
                trigger_type="EQUIPMENT_SURPLUS",
                escalation_hours=24,
                details={"message": "Лишняя техника"},
            )
        ],
    )
    assert updated is not None
    assert updated.severity == "RED"
    assert updated.escalate_at is not None
    await db_session.refresh(project)
    assert project.current_alert_level == "RED"

    # 3b. Empty sync_violations clears vanished YELLOW violation & escalate_at, keeping unresolved RED
    cleaned = await service.sync_violations(project.id, [])
    assert cleaned is not None
    await db_session.refresh(cleaned)
    assert cleaned.severity == "RED"
    assert cleaned.escalate_at is None
    assert [v["type"] for v in cleaned.details["violations"]] == ["EQUIPMENT_DEFICIT"]

    # 4. Engineer resolves as FALSE_ALARM -> project resets to GREEN
    eng_headers = auth_headers_for(engineer)
    resolved = await client.post(
        f"/api/v1/alerts/{alert.id}/resolve",
        json={"action_taken": "FALSE_ALARM", "engineer_comment": "Ложное срабатывание"},
        headers=eng_headers,
    )
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "RESOLVED"

    await db_session.refresh(project)
    assert project.current_alert_level == "GREEN"

    # 5. Double resolve is rejected with 400
    double_resolve = await client.post(
        f"/api/v1/alerts/{alert.id}/resolve",
        json={"action_taken": "FALSE_ALARM", "engineer_comment": "Повтор"},
        headers=eng_headers,
    )
    assert double_resolve.status_code == 400


@pytest.mark.integration
async def test_orange_status_window_duplicate_report_returns_409_and_close(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    engineer = await make_user(roles=["engineer"])
    project = await _create_active_project(db_session, admin.id, engineer.id)

    service = AlertService(db_session)
    alert = await service.sync_violations(
        project.id,
        [
            AlertTriggerRequest(
                project_id=project.id,
                severity="RED",
                trigger_type="WORK_OFF_SCHEDULE",
                details={"message": "Работы вне графика"},
            )
        ],
    )
    assert alert is not None

    eng_headers = auth_headers_for(engineer)

    # Resolving to ORANGE_STATUS without target_deadline fails with 400 and leaves alert OPEN
    missing_deadline = await client.post(
        f"/api/v1/alerts/{alert.id}/resolve",
        json={"action_taken": "ORANGE_STATUS", "engineer_comment": "Штрафной коридор"},
        headers=eng_headers,
    )
    assert missing_deadline.status_code == 400
    await db_session.refresh(alert)
    assert alert.status == "OPEN"

    # Resolve to ORANGE_STATUS with target_deadline
    deadline = datetime.now(timezone.utc) + timedelta(hours=24)
    res = await client.post(
        f"/api/v1/alerts/{alert.id}/resolve",
        json={
            "action_taken": "ORANGE_STATUS",
            "engineer_comment": "Штрафной коридор 24ч",
            "target_deadline": deadline.isoformat(),
        },
        headers=eng_headers,
    )
    assert res.status_code == 200

    # Current special status returns the active ORANGE window
    current_ss = await client.get(
        f"/api/v1/special-statuses/projects/{project.id}/current",
        headers=eng_headers,
    )
    assert current_ss.status_code == 200
    window_id = current_ss.json()["id"]
    assert current_ss.json()["type"] == "ORANGE"

    # First orange report succeeds
    report_payload = {
        "is_plan_caught_up": False,
        "time_lost_hours": "4.5",
        "responsible_party": "Подрядчик ООО Строй",
        "summary_meta": {"reason": "Поломка"},
    }
    first_report = await client.post(
        f"/api/v1/special-statuses/windows/{window_id}/orange-report",
        json=report_payload,
        headers=eng_headers,
    )
    assert first_report.status_code == 200

    # Duplicate orange report on the same window returns 409 (NOT 500 IntegrityError!)
    dup_report = await client.post(
        f"/api/v1/special-statuses/windows/{window_id}/orange-report",
        json=report_payload,
        headers=eng_headers,
    )
    assert dup_report.status_code == 409
    assert dup_report.json()["error"]["code"] == "ORANGE_REPORT_ALREADY_EXISTS"

    # Close special status window
    closed = await client.post(
        f"/api/v1/special-statuses/windows/{window_id}/close",
        json={"close_comment": "Инцидент исчерпан"},
        headers=eng_headers,
    )
    assert closed.status_code == 200
    assert closed.json()["actual_end_time"] is not None

    await db_session.refresh(project)
    assert project.current_special_status == "NONE"


@pytest.mark.integration
async def test_get_current_special_status_raises_404_for_missing_project(
    client, db_session, make_user
):
    from app.services.special_status_service import SpecialStatusService

    admin = await make_user(roles=["admin"])
    missing_id = uuid.uuid4()

    service = SpecialStatusService(db_session)
    with pytest.raises(ProjectNotFoundException):
        await service.get_current_special_status(missing_id)

    resp = await client.get(
        f"/api/v1/special-statuses/projects/{missing_id}/current",
        headers=auth_headers_for(admin),
    )
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "PROJECT_NOT_FOUND"


@pytest.mark.integration
async def test_alert_repo_for_update_refreshes_stale_identity_map(
    db_session, make_user
):
    from sqlalchemy import text
    from app.repositories.alert_repo import AlertRepository
    from app.repositories.project_repo import ProjectRepository

    admin = await make_user(roles=["admin"])
    engineer = await make_user(roles=["engineer"])
    project = await _create_active_project(db_session, admin.id, engineer.id)

    service = AlertService(db_session)
    alert = await service.sync_violations(
        project.id,
        [
            AlertTriggerRequest(
                project_id=project.id,
                severity="RED",
                trigger_type="EQUIPMENT_DEFICIT",
                details={"message": "Тест identity_map"},
            )
        ],
    )
    assert alert is not None

    repo = AlertRepository(db_session)
    project_repo = ProjectRepository(db_session)
    # Pre-load both objects into session.identity_map (simulating initial read before lock)
    cached_alert = await repo.get_alert_by_id(alert.id)
    cached_project = await project_repo.get_by_id(project.id)
    assert cached_alert is not None and cached_alert.status == "OPEN"
    assert cached_project is not None and cached_project.current_alert_level == "RED"

    # Mutate both rows directly via SQL (bypassing ORM identity_map, simulating concurrent commit)
    await db_session.execute(
        text("UPDATE alerts SET status = 'RESOLVED' WHERE id = :aid"),
        {"aid": alert.id},
    )
    await db_session.execute(
        text("UPDATE projects SET current_alert_level = 'GREEN' WHERE id = :pid"),
        {"pid": project.id},
    )

    # for_update=True must use populate_existing=True and overwrite stale identity_map attributes
    reloaded_project = await project_repo.get_by_id(project.id, for_update=True)
    reloaded_alert = await repo.get_alert_by_id(alert.id, for_update=True)
    assert reloaded_project is not None and reloaded_project.current_alert_level == "GREEN"
    assert reloaded_alert is not None and reloaded_alert.status == "RESOLVED"


@pytest.mark.integration
async def test_sync_violations_commit_false_defers_commit_and_accepts_violation_candidate(
    db_session, make_user
):
    from unittest.mock import patch
    from app.core.site_compliance import ViolationCandidate

    admin = await make_user(roles=["admin"])
    engineer = await make_user(roles=["engineer"])
    project = await _create_active_project(db_session, admin.id, engineer.id)
    await db_session.commit()

    service = AlertService(db_session)
    candidate = ViolationCandidate(
        project_id=project.id,
        severity="YELLOW",
        trigger_type="EQUIPMENT_IDLE",
        escalation_hours=12,
        details={"message": "Тест commit=False с ViolationCandidate"},
    )
    with patch.object(db_session, "commit", wraps=db_session.commit) as commit_spy:
        alert = await service.sync_violations(
            project.id, [candidate], commit=False
        )
        assert alert is not None
        assert alert.id is not None
        assert commit_spy.await_count == 0

    # Rollback must undo uncommitted alert + project level mutation atomically
    await db_session.rollback()
    await db_session.refresh(project)
    assert project.current_alert_level == "GREEN"

    # Re-run and explicitly commit
    alert2 = await service.sync_violations(project.id, [candidate], commit=False)
    assert alert2 is not None
    await db_session.commit()
    await db_session.refresh(project)
    assert project.current_alert_level == "YELLOW"
    assert alert2.trigger_type == "EQUIPMENT_IDLE"

