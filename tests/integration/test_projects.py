from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import select

from app.db.models import EquipmentType, Project, ProjectSchedule, ProjectType, StageTemplate
from seed_db import seed_session
from tests.conftest import auth_headers_for


@pytest.mark.integration
async def test_project_crud_settings_and_team_assignments(client, db_session, make_user):
    admin = await make_user(roles=["admin"])
    engineer = await make_user(email="eng.team@example.com", roles=["engineer"])
    plain_user = await make_user(email="plain.team@example.com", roles=["user"])

    ptype = ProjectType(
        code=f"proj_type_{uuid.uuid4().hex[:6]}",
        name="Школа",
        description="Test school",
    )
    db_session.add(ptype)
    await db_session.flush()

    admin_headers = auth_headers_for(admin)
    eng_headers = auth_headers_for(engineer)

    # Non-admin cannot create project
    forbidden = await client.post(
        "/api/v1/projects",
        json={"name": "Blocked", "address": "Addr", "type_id": str(ptype.id)},
        headers=eng_headers,
    )
    assert forbidden.status_code == 403

    # Admin creates project
    created = await client.post(
        "/api/v1/projects",
        json={"name": "School #1", "address": "Main St 1", "type_id": str(ptype.id)},
        headers=admin_headers,
    )
    assert created.status_code == 201
    project_id = created.json()["id"]

    # Update project passport
    updated = await client.patch(
        f"/api/v1/projects/{project_id}",
        json={"name": "School #1 Renovated"},
        headers=admin_headers,
    )
    assert updated.status_code == 200
    assert updated.json()["name"] == "School #1 Renovated"

    # Engineer without assignment cannot see project
    assert (
        await client.get(f"/api/v1/projects/{project_id}", headers=eng_headers)
    ).status_code == 403

    # User without global engineer qualification cannot be assigned as engineer
    bad_qual = await client.post(
        f"/api/v1/projects/{project_id}/assignments",
        json={"user_id": str(plain_user.id), "role_in_project": "engineer"},
        headers=admin_headers,
    )
    assert bad_qual.status_code == 400

    # Assign engineer by uppercase email (tests case-insensitive email lookup)
    assigned = await client.post(
        f"/api/v1/projects/{project_id}/assignments",
        json={"user_id": "ENG.TEAM@EXAMPLE.COM", "role_in_project": "engineer"},
        headers=admin_headers,
    )
    assert assigned.status_code == 201
    assignment_id = assigned.json()["id"]

    # Duplicate assignment is rejected
    dup_assign = await client.post(
        f"/api/v1/projects/{project_id}/assignments",
        json={"user_id": str(engineer.id), "role_in_project": "engineer"},
        headers=admin_headers,
    )
    assert dup_assign.status_code == 400

    # Assigned engineer can now view project and update project settings
    assert (
        await client.get(f"/api/v1/projects/{project_id}", headers=eng_headers)
    ).status_code == 200

    put_settings = await client.put(
        f"/api/v1/projects/{project_id}/settings",
        json={
            "yellow_to_red_timeout_hours": 24,
            "idle_threshold_minutes": 45,
            "frame_retention_days": 14,
        },
        headers=eng_headers,
    )
    assert put_settings.status_code == 200
    assert put_settings.json()["yellow_to_red_timeout_hours"] == 24

    # Remove assignment revokes access
    removed = await client.delete(
        f"/api/v1/projects/{project_id}/assignments/{assignment_id}",
        headers=admin_headers,
    )
    assert removed.status_code == 200
    assert (
        await client.get(f"/api/v1/projects/{project_id}", headers=eng_headers)
    ).status_code == 403


@pytest.mark.integration
async def test_registry_progress_matches_live_summary_with_multiple_active_stages(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    ptype = ProjectType(
        code=f"prog_{uuid.uuid4().hex[:6]}",
        name="Жилой дом",
        description="Progress parity test",
    )
    db_session.add(ptype)
    await db_session.flush()

    proj = Project(
        name="Progress Parity Object",
        address="Parity Ave 1",
        type_id=ptype.id,
        creator_id=admin.id,
        status="ACTIVE",
        schedule_status="ACTIVE",
    )
    db_session.add(proj)
    await db_session.flush()

    now = datetime.now(timezone.utc)
    # 1 completed stage (10 days) + 2 simultaneous IN_PROGRESS/DELAYED stages (10 days each, started 20 days ago)
    # Only the FIRST active stage should contribute (capped at 95% = 9.5 days), so earned = 19.5 / 30 = 65.0%
    stages = [
        ProjectSchedule(
            project_id=proj.id,
            stage_name="S1",
            substage_name="Sub 1",
            sequence_order=1,
            base_start_date=now - timedelta(days=30),
            base_end_date=now - timedelta(days=20),
            status="COMPLETED",
        ),
        ProjectSchedule(
            project_id=proj.id,
            stage_name="S2",
            substage_name="Sub 2",
            sequence_order=2,
            base_start_date=now - timedelta(days=20),
            base_end_date=now - timedelta(days=10),
            status="DELAYED",
        ),
        ProjectSchedule(
            project_id=proj.id,
            stage_name="S3",
            substage_name="Sub 3",
            sequence_order=3,
            base_start_date=now - timedelta(days=20),
            base_end_date=now - timedelta(days=10),
            status="IN_PROGRESS",
        ),
    ]
    db_session.add_all(stages)
    await db_session.flush()

    headers = auth_headers_for(admin)
    registry_resp = await client.get("/api/v1/projects?limit=200", headers=headers)
    assert registry_resp.status_code == 200
    proj_item = next(p for p in registry_resp.json() if p["id"] == str(proj.id))

    summary_resp = await client.get(
        f"/api/v1/projects/{proj.id}/live-summary", headers=headers
    )
    assert summary_resp.status_code == 200

    assert proj_item["physical_progress_percent"] == 65.0
    assert (
        proj_item["physical_progress_percent"]
        == summary_resp.json()["physical_progress_percent"]
    )


@pytest.mark.integration
async def test_registry_progress_is_zero_for_empty_draft_and_zero_duration_projects(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    ptype = ProjectType(
        code=f"empty_{uuid.uuid4().hex[:6]}",
        name="Паркинг",
        description="Empty progress test",
    )
    db_session.add(ptype)
    await db_session.flush()

    empty_proj = Project(
        name="Empty Draft Project",
        address="Zero St 1",
        type_id=ptype.id,
        creator_id=admin.id,
        status="DRAFT",
        schedule_status="DRAFT",
    )
    zero_dur_proj = Project(
        name="Zero Duration Project",
        address="Zero St 2",
        type_id=ptype.id,
        creator_id=admin.id,
        status="ACTIVE",
        schedule_status="ACTIVE",
    )
    db_session.add_all([empty_proj, zero_dur_proj])
    await db_session.flush()

    now = datetime.now(timezone.utc)
    db_session.add(
        ProjectSchedule(
            project_id=zero_dur_proj.id,
            stage_name="Instant",
            substage_name="Instant Sub",
            sequence_order=1,
            base_start_date=now,
            base_end_date=now,
            status="COMPLETED",
        )
    )
    await db_session.flush()

    headers = auth_headers_for(admin)
    resp = await client.get("/api/v1/projects?limit=200", headers=headers)
    assert resp.status_code == 200
    by_id = {p["id"]: p for p in resp.json()}

    assert by_id[str(empty_proj.id)]["physical_progress_percent"] == 0.0
    assert by_id[str(zero_dur_proj.id)]["physical_progress_percent"] == 0.0


@pytest.mark.integration
async def test_seed_session_is_idempotent_and_preserves_template_uuids(db_session):
    await seed_session(db_session)

    first_templates = {
        (t.type_id, t.sequence_order): t.id
        for t in (await db_session.scalars(select(StageTemplate))).all()
    }
    assert len(first_templates) > 0

    dump_truck = await db_session.scalar(
        select(EquipmentType).where(EquipmentType.code == "dump_truck")
    )
    truck = await db_session.scalar(
        select(EquipmentType).where(EquipmentType.code == "truck")
    )
    assert dump_truck is not None and "truck" not in dump_truck.ml_class_names
    assert truck is not None and "truck" in truck.ml_class_names

    # Re-run seed_session: UUIDs of all StageTemplates must remain identical
    await seed_session(db_session)
    second_templates = {
        (t.type_id, t.sequence_order): t.id
        for t in (await db_session.scalars(select(StageTemplate))).all()
    }
    assert second_templates == first_templates
