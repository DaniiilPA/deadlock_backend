from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.db.models import (
    Alert,
    AuditTrail,
    EquipmentType,
    OrangeStatusReport,
    Project,
    ProjectAssignment,
    ProjectSchedule,
    ProjectType,
    SpecialStatusWindow,
)
from app.schemas import AlertTriggerRequest
from app.services.alert_service import AlertService
from app.services.analytics_service import AnalyticsService
from app.services.schedule_service import ScheduleService
from tests.conftest import auth_headers_for


async def _ensure_equipment_types(db_session, *codes: tuple[str, str]) -> None:
    for code, name in codes:
        existing = await db_session.scalar(
            select(EquipmentType).where(EquipmentType.code == code)
        )
        if not existing:
            db_session.add(EquipmentType(code=code, name=name, ml_class_names=[code]))
    await db_session.flush()


async def _create_project_type(db_session, *, is_active: bool = True) -> ProjectType:
    ptype = ProjectType(
        code=f"s8_type_{uuid.uuid4().hex[:8]}",
        name="Stage 8 Test Type",
        description="Stage 8 regression type",
        is_active=is_active,
    )
    db_session.add(ptype)
    await db_session.flush()
    return ptype


@pytest.mark.integration
async def test_partial_unique_active_special_window_and_replacement_flush(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    engineer = await make_user(roles=["engineer"])
    ptype = await _create_project_type(db_session)

    project = Project(
        name="Special Window Project",
        address="Window St 1",
        type_id=ptype.id,
        creator_id=admin.id,
        status="ACTIVE",
        schedule_status="ACTIVE",
        yellow_alert_started_at=datetime.now(timezone.utc) - timedelta(hours=5),
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(
        ProjectAssignment(
            project_id=project.id, user_id=engineer.id, role_in_project="engineer"
        )
    )
    await db_session.flush()

    service = AlertService(db_session)
    eng_headers = auth_headers_for(engineer)

    # 1. Resolve first alert -> rejects past target_deadline with 400
    alert1 = await service.sync_violations(
        project.id,
        [
            AlertTriggerRequest(
                project_id=project.id,
                severity="RED",
                trigger_type="WORK_OFF_SCHEDULE",
                details={"message": "Ночные работы"},
            )
        ],
    )
    assert alert1 is not None

    past_deadline = datetime.now(timezone.utc) - timedelta(minutes=5)
    bad_deadline = await client.post(
        f"/api/v1/alerts/{alert1.id}/resolve",
        json={
            "action_taken": "PURPLE_STATUS",
            "engineer_comment": "Некорректный прошлый дедлайн",
            "target_deadline": past_deadline.isoformat(),
        },
        headers=eng_headers,
    )
    assert bad_deadline.status_code == 400
    await db_session.refresh(alert1)
    assert alert1.status == "OPEN"

    # 2. Resolve first alert into PURPLE -> resets yellow_alert_started_at to None
    future_deadline = datetime.now(timezone.utc) + timedelta(hours=12)
    ok_purple = await client.post(
        f"/api/v1/alerts/{alert1.id}/resolve",
        json={
            "action_taken": "PURPLE_STATUS",
            "engineer_comment": "Согласовано ДС",
            "target_deadline": future_deadline.isoformat(),
        },
        headers=eng_headers,
    )
    assert ok_purple.status_code == 200
    await db_session.refresh(project)
    assert project.current_special_status == "PURPLE"
    assert project.yellow_alert_started_at is None

    # 3. DB-level partial unique constraint forbids a second simultaneous active window
    async with db_session.begin_nested():
        db_session.add(
            SpecialStatusWindow(
                project_id=project.id,
                alert_id=alert1.id,
                type="ORANGE",
                created_by_user_id=engineer.id,
                start_time=datetime.now(timezone.utc),
                target_deadline=future_deadline,
                reason_comment="Duplicate active window",
            )
        )
        with pytest.raises(IntegrityError):
            await db_session.flush()

    # 4. Resolving a second alert into ORANGE cleanly closes old PURPLE window before inserting new one
    alert2 = await service.sync_violations(
        project.id,
        [
            AlertTriggerRequest(
                project_id=project.id,
                severity="RED",
                trigger_type="EQUIPMENT_DEFICIT",
                details={"message": "Новый инцидент"},
            )
        ],
    )
    assert alert2 is not None
    ok_orange = await client.post(
        f"/api/v1/alerts/{alert2.id}/resolve",
        json={
            "action_taken": "ORANGE_STATUS",
            "engineer_comment": "Перевод в штрафной коридор",
            "target_deadline": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
        },
        headers=eng_headers,
    )
    assert ok_orange.status_code == 200

    windows = (
        await db_session.scalars(
            select(SpecialStatusWindow)
            .where(SpecialStatusWindow.project_id == project.id)
            .order_by(SpecialStatusWindow.start_time.asc())
        )
    ).all()
    assert len(windows) == 2
    assert windows[0].actual_end_time is not None
    assert windows[1].actual_end_time is None
    assert windows[1].type == "ORANGE"


@pytest.mark.integration
async def test_expire_special_statuses_and_escalate_naive_dt_and_isolation(
    db_session, make_user, monkeypatch: pytest.MonkeyPatch
):
    admin = await make_user(roles=["admin"])
    ptype = await _create_project_type(db_session)
    now = datetime.now(timezone.utc)

    p_fail = Project(
        name="Expire Fail Obj",
        address="Exp 0",
        type_id=ptype.id,
        creator_id=admin.id,
        status="ACTIVE",
        schedule_status="ACTIVE",
        current_special_status="PURPLE",
        current_alert_level="GREEN",
    )
    p1 = Project(
        name="Expire Obj 1",
        address="Exp 1",
        type_id=ptype.id,
        creator_id=admin.id,
        status="ACTIVE",
        schedule_status="ACTIVE",
        current_special_status="PURPLE",
        current_alert_level="GREEN",
    )
    p2 = Project(
        name="Escalate Naive Obj",
        address="Esc 2",
        type_id=ptype.id,
        creator_id=admin.id,
        status="ACTIVE",
        schedule_status="ACTIVE",
        current_alert_level="YELLOW",
    )
    db_session.add_all([p_fail, p1, p2])
    await db_session.flush()

    alert_fail = Alert(
        project_id=p_fail.id,
        severity="RED",
        trigger_type="EQUIPMENT_DEFICIT",
        status="RESOLVED",
        triggered_at=now - timedelta(days=2),
        resolved_at=now - timedelta(days=2),
        details={"violations": []},
    )
    alert_done = Alert(
        project_id=p1.id,
        severity="RED",
        trigger_type="EQUIPMENT_DEFICIT",
        status="RESOLVED",
        triggered_at=now - timedelta(days=2),
        resolved_at=now - timedelta(days=2),
        details={"violations": []},
    )
    # Naive ISO timestamp inside JSONB escalate_at must be normalized via ensure_utc (no TypeError)
    naive_past_iso = (now - timedelta(hours=1)).replace(tzinfo=None).isoformat()
    alert_naive = Alert(
        project_id=p2.id,
        severity="YELLOW",
        trigger_type="EQUIPMENT_DEFICIT",
        status="OPEN",
        triggered_at=now - timedelta(days=2),
        escalate_at=now - timedelta(hours=1),
        details={
            "violations": [
                {
                    "type": "EQUIPMENT_DEFICIT",
                    "severity": "YELLOW",
                    "escalate_at": naive_past_iso,
                    "details": {},
                }
            ]
        },
    )
    db_session.add_all([alert_fail, alert_done, alert_naive])
    await db_session.flush()

    failing_window = SpecialStatusWindow(
        project_id=p_fail.id,
        alert_id=alert_fail.id,
        type="PURPLE",
        created_by_user_id=admin.id,
        start_time=now - timedelta(days=2),
        target_deadline=now - timedelta(minutes=15),
        reason_comment="Window that fails during expiry",
    )
    expired_window = SpecialStatusWindow(
        project_id=p1.id,
        alert_id=alert_done.id,
        type="PURPLE",
        created_by_user_id=admin.id,
        start_time=now - timedelta(days=2),
        target_deadline=now - timedelta(minutes=10),
        reason_comment="Expired purple",
    )
    db_session.add_all([failing_window, expired_window])
    await db_session.commit()

    failing_window_id = failing_window.id
    expired_window_id = expired_window.id
    alert_naive_id = alert_naive.id

    from app.services.special_status_service import SpecialStatusService

    service = AlertService(db_session)
    special_svc = SpecialStatusService(db_session, alert_repo=service._repo)

    # 1. Escalate alert with naive JSONB escalate_at
    escalated = await service.check_and_escalate_alerts()
    assert alert_naive_id in escalated
    await db_session.refresh(alert_naive)
    await db_session.refresh(p2)
    assert alert_naive.severity == "RED"
    assert p2.current_alert_level == "RED"

    # 2. Per-window error isolation: inject failure on failing_window, verify expired_window still expires
    real_get_window = service._repo.get_special_window_by_id

    async def _flaky_get_window(window_id, *, for_update=False):
        if window_id == failing_window_id:
            raise RuntimeError("Simulated DB lock error on failing project")
        return await real_get_window(window_id, for_update=for_update)

    monkeypatch.setattr(service._repo, "get_special_window_by_id", _flaky_get_window)
    expired = await special_svc.check_and_expire_special_statuses()
    assert expired_window_id in expired
    assert failing_window_id not in expired
    await db_session.refresh(expired_window)
    await db_session.refresh(p1)
    assert expired_window.actual_end_time is not None
    assert p1.current_special_status == "NONE"

    # 3. Verify populate_existing=True reloads stale cached SpecialStatusWindow mutated via SQL
    monkeypatch.setattr(service._repo, "get_special_window_by_id", real_get_window)
    cached_window = await service._repo.get_special_window_by_id(failing_window_id)
    assert cached_window is not None and cached_window.actual_end_time is None
    await db_session.execute(
        text("UPDATE special_status_windows SET actual_end_time = :ts WHERE id = :wid"),
        {"ts": now, "wid": failing_window_id},
    )
    reloaded = await service._repo.get_special_window_by_id(
        failing_window_id, for_update=True
    )
    assert reloaded is not None and reloaded.actual_end_time is not None

    # 4. Subsequent run skips already-closed windows
    assert await special_svc.check_and_expire_special_statuses() == []


@pytest.mark.integration
async def test_bulk_sync_deletes_omitted_honors_allowed_and_validates_fk(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    await _ensure_equipment_types(
        db_session, ("excavator", "Экскаватор"), ("dump_truck", "Самосвал")
    )
    ptype = await _create_project_type(db_session)
    project = Project(
        name="Bulk Sync Project",
        address="Sync 1",
        type_id=ptype.id,
        creator_id=admin.id,
        status="DRAFT",
        schedule_status="DRAFT",
    )
    db_session.add(project)
    await db_session.flush()

    now = datetime.now(timezone.utc)
    s1 = ProjectSchedule(
        project_id=project.id,
        stage_name="Этап 1",
        substage_name="Подэтап 1",
        sequence_order=1,
        base_start_date=now,
        base_end_date=now + timedelta(days=5),
        phantom_start_date=now,
        phantom_end_date=now + timedelta(days=5),
        status="PLANNED",
    )
    s2 = ProjectSchedule(
        project_id=project.id,
        stage_name="Этап 2",
        substage_name="Подэтап 2",
        sequence_order=2,
        base_start_date=now + timedelta(days=5),
        base_end_date=now + timedelta(days=10),
        phantom_start_date=now + timedelta(days=5),
        phantom_end_date=now + timedelta(days=10),
        status="PLANNED",
    )
    db_session.add_all([s1, s2])
    await db_session.flush()

    headers = auth_headers_for(admin)

    # 1. Unknown equipment_type returns 400 (NOT 500 FK violation)
    bad_fk = await client.put(
        f"/api/v1/projects/{project.id}/schedules/bulk-sync",
        json={
            "stages": [
                {
                    "id": str(s1.id),
                    "stage_name": "Этап 1",
                    "substage_name": "Подэтап 1",
                    "sequence_order": 1,
                    "base_start_date": now.isoformat(),
                    "base_end_date": (now + timedelta(days=5)).isoformat(),
                    "equipment_requirements": [
                        {"equipment_type": "ufo_spaceship", "required_count": 1, "is_required": True}
                    ],
                }
            ]
        },
        headers=headers,
    )
    assert bad_fk.status_code == 400

    # 2. Duplicate sequence_order returns 400
    dup_order = await client.put(
        f"/api/v1/projects/{project.id}/schedules/bulk-sync",
        json={
            "stages": [
                {
                    "id": str(s1.id),
                    "stage_name": "Этап 1",
                    "substage_name": "Подэтап 1",
                    "sequence_order": 1,
                    "base_start_date": now.isoformat(),
                    "base_end_date": (now + timedelta(days=5)).isoformat(),
                },
                {
                    "id": str(s2.id),
                    "stage_name": "Этап 2",
                    "substage_name": "Подэтап 2",
                    "sequence_order": 1,
                    "base_start_date": (now + timedelta(days=5)).isoformat(),
                    "base_end_date": (now + timedelta(days=10)).isoformat(),
                },
            ]
        },
        headers=headers,
    )
    assert dup_order.status_code == 400

    # 3. Omitting s2 deletes it, and allowed_equipment on s1 is preserved
    sync_ok = await client.put(
        f"/api/v1/projects/{project.id}/schedules/bulk-sync",
        json={
            "stages": [
                {
                    "id": str(s1.id),
                    "stage_name": "Этап 1 (обновлён)",
                    "substage_name": "Подэтап 1",
                    "sequence_order": 1,
                    "base_start_date": now.isoformat(),
                    "base_end_date": (now + timedelta(days=6)).isoformat(),
                    "allowed_equipment": ["dump_truck:2"],
                    "equipment_requirements": [
                        {"equipment_type": "excavator", "required_count": 1, "is_required": True}
                    ],
                }
            ]
        },
        headers=headers,
    )
    assert sync_ok.status_code == 200

    schedules_resp = await client.get(
        f"/api/v1/projects/{project.id}/schedules", headers=headers
    )
    assert schedules_resp.status_code == 200
    items = schedules_resp.json()
    assert len(items) == 1
    assert items[0]["id"] == str(s1.id)
    assert items[0]["allowed_equipment"] == ["dump_truck:2"]


@pytest.mark.integration
async def test_schedule_lifecycle_draft_guards_completed_transition_and_base_shift(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    ptype = await _create_project_type(db_session)
    project = Project(
        name="Lifecycle Project",
        address="Life 1",
        type_id=ptype.id,
        creator_id=admin.id,
        status="DRAFT",
        schedule_status="DRAFT",
    )
    db_session.add(project)
    await db_session.flush()

    now = datetime.now(timezone.utc)
    stage = ProjectSchedule(
        project_id=project.id,
        stage_name="Этап 1",
        substage_name="Котлован",
        sequence_order=1,
        base_start_date=now - timedelta(days=10),
        base_end_date=now - timedelta(days=2),
        phantom_start_date=now - timedelta(days=10),
        phantom_end_date=now - timedelta(days=2),
        status="DELAYED",
        actual_start_date=now - timedelta(days=10),
    )
    db_session.add(stage)
    await db_session.flush()

    headers = auth_headers_for(admin)

    # DRAFT guards block start, complete-early, and cascade-shift
    assert (
        await client.post(
            f"/api/v1/projects/{project.id}/schedules/{stage.id}/start",
            headers=headers,
        )
    ).status_code == 400
    assert (
        await client.post(
            f"/api/v1/projects/{project.id}/schedules/{stage.id}/complete-early",
            json={
                "actual_end_date": now.isoformat(),
                "foreman_comment": "Рано в DRAFT",
            },
            headers=headers,
        )
    ).status_code == 400
    assert (
        await client.post(
            f"/api/v1/projects/{project.id}/schedules/cascade-shift",
            json={
                "from_schedule_id": str(stage.id),
                "shift_days": 5,
                "target_timeline": "BASE",
                "reason_comment": "Сдвиг в DRAFT",
            },
            headers=headers,
        )
    ).status_code == 400

    # Confirm schedule -> ACTIVE
    assert (
        await client.post(
            f"/api/v1/projects/{project.id}/schedules/confirm", headers=headers
        )
    ).status_code == 200

    # Cannot manually start an already-DELAYED stage (preserves original actual_start_date)
    start_delayed = await client.post(
        f"/api/v1/projects/{project.id}/schedules/{stage.id}/start",
        headers=headers,
    )
    assert start_delayed.status_code == 400
    assert start_delayed.json()["error"]["code"] == "INVALID_PROJECT_STATUS"

    # Shift DELAYED stage +20 days into future on BASE -> reverts to PLANNED & syncs phantom dates
    shift_resp = await client.post(
        f"/api/v1/projects/{project.id}/schedules/cascade-shift",
        json={
            "from_schedule_id": str(stage.id),
            "shift_days": 20,
            "target_timeline": "BASE",
            "reason_comment": "Перенос старта по ДС",
        },
        headers=headers,
    )
    assert shift_resp.status_code == 200
    await db_session.refresh(stage)
    assert stage.status == "PLANNED"
    assert stage.actual_start_date is None
    assert stage.phantom_start_date == stage.base_start_date
    assert stage.phantom_end_date == stage.base_end_date

    # Live summary immediately sees NOT_STARTED (reflecting synced phantom dates)
    summary = await client.get(
        f"/api/v1/projects/{project.id}/live-summary", headers=headers
    )
    assert summary.status_code == 200
    assert summary.json()["current_stage"]["progress_status"] == "NOT_STARTED"

    # Complete the only stage -> project transitions to COMPLETED and cannot be re-started
    done = await client.post(
        f"/api/v1/projects/{project.id}/schedules/{stage.id}/complete-early",
        json={
            "actual_end_date": now.isoformat(),
            "foreman_comment": "Все работы сданы",
        },
        headers=headers,
    )
    assert done.status_code == 200
    await db_session.refresh(project)
    assert project.status == "COMPLETED"

    audits = (
        await db_session.scalars(
            select(AuditTrail.action_type).where(AuditTrail.project_id == project.id)
        )
    ).all()
    assert "PROJECT_COMPLETED" in audits

    # Re-opening or re-completing COMPLETED stage is rejected
    assert (
        await client.post(
            f"/api/v1/projects/{project.id}/schedules/{stage.id}/start",
            headers=headers,
        )
    ).status_code == 400
    assert (
        await client.post(
            f"/api/v1/projects/{project.id}/schedules/{stage.id}/complete-early",
            json={
                "actual_end_date": now.isoformat(),
                "foreman_comment": "Повторное закрытие",
            },
            headers=headers,
        )
    ).status_code == 400


@pytest.mark.integration
async def test_cascade_shift_is_atomic_single_commit_and_rolls_back_on_error(
    db_session, make_user, monkeypatch: pytest.MonkeyPatch
):
    admin = await make_user(roles=["admin"])
    ptype = await _create_project_type(db_session)
    project = Project(
        name="Atomic Shift Project",
        address="Atomic 1",
        type_id=ptype.id,
        creator_id=admin.id,
        status="ACTIVE",
        schedule_status="ACTIVE",
    )
    db_session.add(project)
    await db_session.flush()

    now = datetime.now(timezone.utc)
    orig_start = now - timedelta(days=5)
    orig_end = now + timedelta(days=5)
    stage = ProjectSchedule(
        project_id=project.id,
        stage_name="S1",
        substage_name="Sub 1",
        sequence_order=1,
        base_start_date=orig_start,
        base_end_date=orig_end,
        phantom_start_date=orig_start,
        phantom_end_date=orig_end,
        status="PLANNED",
    )
    db_session.add(stage)
    await db_session.commit()
    project_id = project.id
    stage_id = stage.id
    admin_id = admin.id

    service = ScheduleService(db_session)
    real_commit = db_session.commit

    # 1. If final commit raises, NO intermediate commit occurred in sync_stage_statuses -> full rollback
    async def _failing_commit():
        raise RuntimeError("Simulated commit failure")

    monkeypatch.setattr(db_session, "commit", _failing_commit)
    with pytest.raises(RuntimeError, match="Simulated commit failure"):
        await service.cascade_shift(
            project_id=project_id,
            from_schedule_id=stage_id,
            shift_days=2,
            target_timeline="BASE",
            reason_comment="Should roll back completely",
            document_reference="ДС-ERR",
            close_special_status=False,
            user_id=admin_id,
        )
    await db_session.rollback()
    await db_session.refresh(stage)
    assert stage.base_start_date == orig_start
    assert stage.status == "PLANNED"

    # 2. On success, cascade_shift commits strictly ONCE (no premature commit inside sync_stage_statuses)
    commit_calls = 0

    async def _counting_commit():
        nonlocal commit_calls
        commit_calls += 1
        return await real_commit()

    monkeypatch.setattr(db_session, "commit", _counting_commit)

    await service.cascade_shift(
        project_id=project_id,
        from_schedule_id=stage_id,
        shift_days=2,
        target_timeline="BASE",
        reason_comment="Atomic commit check",
        document_reference="ДС-1",
        close_special_status=False,
        user_id=admin_id,
    )
    assert commit_calls == 1


@pytest.mark.integration
async def test_demoted_creator_and_assigned_engineer_lose_access_and_last_admin_protected(
    client, db_session, make_user
):
    # Ensure we test against exact admin set in this isolated transaction
    await db_session.execute(
        text("UPDATE users SET roles = ARRAY['user']::text[] WHERE 'admin' = ANY(roles)")
    )
    only_admin = await make_user(email="only.admin@example.com", roles=["admin"])
    creator_eng = await make_user(email="creator.eng@example.com", roles=["engineer"])
    assigned_eng = await make_user(email="assigned.eng@example.com", roles=["engineer"])
    ptype = await _create_project_type(db_session)

    project = Project(
        name="RBAC Revoke Object",
        address="Revoke 1",
        type_id=ptype.id,
        creator_id=creator_eng.id,
        status="ACTIVE",
        schedule_status="ACTIVE",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(
        ProjectAssignment(
            project_id=project.id, user_id=assigned_eng.id, role_in_project="engineer"
        )
    )
    await db_session.flush()

    admin_headers = auth_headers_for(only_admin)
    creator_headers = auth_headers_for(creator_eng)
    assigned_headers = auth_headers_for(assigned_eng)

    # Cannot demote the last active admin
    demote_last = await client.patch(
        "/api/v1/auth/users/roles",
        json={"email": "only.admin@example.com", "roles": ["user"]},
        headers=admin_headers,
    )
    assert demote_last.status_code == 400
    assert demote_last.json()["error"]["code"] == "LAST_ADMIN_PROTECTED"

    # Before demotion: both see the project
    assert (
        await client.get(f"/api/v1/projects/{project.id}", headers=creator_headers)
    ).status_code == 200
    assert (
        await client.get(f"/api/v1/projects/{project.id}", headers=assigned_headers)
    ).status_code == 200

    # Demote both to plain ["user"]
    for email in ("creator.eng@example.com", "assigned.eng@example.com"):
        res = await client.patch(
            "/api/v1/auth/users/roles",
            json={"email": email, "roles": ["user"]},
            headers=admin_headers,
        )
        assert res.status_code == 200

    # After demotion: both immediately lose project detail, alerts, cameras, and registry visibility
    for hdrs in (creator_headers, assigned_headers):
        assert (
            await client.get(f"/api/v1/projects/{project.id}", headers=hdrs)
        ).status_code == 403
        assert (
            await client.get(
                f"/api/v1/alerts?project_id={project.id}", headers=hdrs
            )
        ).status_code == 403
        assert (
            await client.post(
                f"/api/v1/projects/{project.id}/cameras",
                json={"stream_url": "http://mock_camera:8081/c1"},
                headers=hdrs,
            )
        ).status_code == 403
        reg = await client.get("/api/v1/projects", headers=hdrs)
        assert reg.status_code == 200
        assert reg.json() == []


@pytest.mark.integration
async def test_refresh_401_sends_delete_cookie_and_respects_cookie_name_and_pagination(
    client, db_session, make_user, monkeypatch: pytest.MonkeyPatch
):
    # 1. Invalid refresh cookie must return 401 AND send Set-Cookie with Max-Age=0
    monkeypatch.setattr(settings, "COOKIE_NAME", "custom_refresh_cookie")
    bad_refresh = await client.post(
        "/api/v1/auth/refresh",
        headers={"Cookie": "custom_refresh_cookie=invalid_raw_token"},
    )
    assert bad_refresh.status_code == 401
    set_cookie_header = bad_refresh.headers.get("set-cookie", "")
    assert "custom_refresh_cookie=" in set_cookie_header
    assert "Max-Age=0" in set_cookie_header

    # 2. Register & refresh using custom COOKIE_NAME succeeds
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "custom.cookie@example.com",
            "password": "StrongPassword123",
            "first_name": "Custom",
            "last_name": "Cookie",
        },
    )
    assert reg.status_code == 201
    raw_cookie = reg.cookies["custom_refresh_cookie"]

    ok_refresh = await client.post(
        "/api/v1/auth/refresh",
        headers={"Cookie": f"custom_refresh_cookie={raw_cookie}"},
    )
    assert ok_refresh.status_code == 200
    rotated = ok_refresh.cookies["custom_refresh_cookie"]
    assert rotated != raw_cookie

    # Logout honors custom COOKIE_NAME
    logout_resp = await client.post(
        "/api/v1/auth/logout",
        headers={"Cookie": f"custom_refresh_cookie={rotated}"},
    )
    assert logout_resp.status_code == 200
    after_logout = await client.post(
        "/api/v1/auth/refresh",
        headers={"Cookie": f"custom_refresh_cookie={rotated}"},
    )
    assert after_logout.status_code == 401

    # 3. Pagination bounds on /auth/users and /special-statuses/projects/{id}/orange-reports
    admin = await make_user(roles=["admin"])
    ptype = await _create_project_type(db_session)
    proj = Project(
        name="Paginate Obj",
        address="Pag 1",
        type_id=ptype.id,
        creator_id=admin.id,
    )
    db_session.add(proj)
    await db_session.flush()

    headers = auth_headers_for(admin)
    for url in (
        "/api/v1/auth/users?limit=0",
        "/api/v1/auth/users?limit=201",
        "/api/v1/auth/users?offset=-1",
        f"/api/v1/special-statuses/projects/{proj.id}/orange-reports?limit=0",
        f"/api/v1/special-statuses/projects/{proj.id}/orange-reports?limit=201",
        f"/api/v1/special-statuses/projects/{proj.id}/orange-reports?offset=-1",
    ):
        resp = await client.get(url, headers=headers)
        assert resp.status_code == 400, f"Expected 400 for {url}, got {resp.status_code}"

    # 4. Inactive ProjectType is rejected on POST /projects
    inactive_type = await _create_project_type(db_session, is_active=False)
    bad_proj = await client.post(
        "/api/v1/projects",
        json={
            "name": "Archived Type Object",
            "address": "Old St 1",
            "type_id": str(inactive_type.id),
        },
        headers=headers,
    )
    assert bad_proj.status_code == 400
    assert bad_proj.json()["error"]["code"] == "INACTIVE_PROJECT_TYPE"


@pytest.mark.integration
async def test_department_overview_no_double_counting_and_live_summary_days_clamp(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    ptype = await _create_project_type(db_session)
    headers = auth_headers_for(admin)

    # Clear any pre-existing projects inside this isolated SAVEPOINT so exact KPI sum is verified
    await db_session.execute(text("DELETE FROM projects"))
    await db_session.flush()

    projects = [
        Project(
            name="Green Obj",
            address="G1",
            type_id=ptype.id,
            creator_id=admin.id,
            current_alert_level="GREEN",
            current_special_status="NONE",
        ),
        Project(
            name="Yellow Obj",
            address="Y1",
            type_id=ptype.id,
            creator_id=admin.id,
            current_alert_level="YELLOW",
            current_special_status="NONE",
        ),
        Project(
            name="Purple Obj",
            address="P1",
            type_id=ptype.id,
            creator_id=admin.id,
            current_alert_level="GREEN",
            current_special_status="PURPLE",
        ),
        Project(
            name="Orange Obj",
            address="O1",
            type_id=ptype.id,
            creator_id=admin.id,
            current_alert_level="GREEN",
            current_special_status="ORANGE",
        ),
    ]
    db_session.add_all(projects)
    await db_session.flush()

    overview = await client.get(
        "/api/v1/analytics/department-overview", headers=headers
    )
    assert overview.status_code == 200
    data = overview.json()
    assert data["total_projects"] == 4
    assert data["green_count"] == 1
    assert data["yellow_count"] == 1
    assert data["red_count"] == 0
    assert data["purple_count"] == 1
    assert data["orange_count"] == 1
    assert (
        data["green_count"]
        + data["yellow_count"]
        + data["red_count"]
        + data["purple_count"]
        + data["orange_count"]
        == data["total_projects"]
    )

    # Verify days_current <= days_total_stage at exact boundary now == c_end
    now = datetime.now(timezone.utc)
    green_proj = projects[0]
    stage = ProjectSchedule(
        project_id=green_proj.id,
        stage_name="Boundary",
        substage_name="Boundary Sub",
        sequence_order=1,
        base_start_date=now - timedelta(days=5),
        base_end_date=now + timedelta(seconds=1),
        phantom_start_date=now - timedelta(days=5),
        phantom_end_date=now + timedelta(seconds=1),
        status="IN_PROGRESS",
    )
    db_session.add(stage)
    await db_session.flush()

    summary = await AnalyticsService(db_session).get_live_summary(green_proj.id)
    assert summary.current_stage is not None
    assert summary.current_stage.days_current <= summary.current_stage.days_total_stage
    assert summary.current_stage.days_total_stage == 5
    assert summary.current_stage.days_current == 5

    # Verify orange_reports list endpoint works with limit & offset
    alert = Alert(
        project_id=green_proj.id,
        severity="RED",
        trigger_type="EQUIPMENT_DEFICIT",
        status="RESOLVED",
        triggered_at=now,
        resolved_at=now,
        details={"violations": []},
    )
    db_session.add(alert)
    await db_session.flush()
    window = SpecialStatusWindow(
        project_id=green_proj.id,
        alert_id=alert.id,
        type="ORANGE",
        created_by_user_id=admin.id,
        start_time=now,
        target_deadline=now + timedelta(hours=12),
        reason_comment="Test report list",
    )
    db_session.add(window)
    await db_session.flush()
    db_session.add(
        OrangeStatusReport(
            special_status_window_id=window.id,
            is_plan_caught_up=False,
            time_lost_hours=3.5,
            responsible_party="Подрядчик",
            summary_meta={},
        )
    )
    await db_session.flush()

    reports = await client.get(
        f"/api/v1/special-statuses/projects/{green_proj.id}/orange-reports?limit=10&offset=0",
        headers=headers,
    )
    assert reports.status_code == 200
    assert len(reports.json()) == 1
