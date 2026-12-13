from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import uuid

import pytest

from app.api.dependencies import get_client_ip
from app.core.config import settings
from app.db.models import Project, ProjectAssignment, ProjectSchedule, ProjectType
from tests.conftest import auth_headers_for


async def _seed_two_projects_with_schedules(db_session, creator_id: uuid.UUID):
    ptype = ProjectType(
        code=f"type_{uuid.uuid4().hex[:6]}",
        name="Жилой дом",
        description="Test type",
    )
    db_session.add(ptype)
    await db_session.flush()

    proj_a = Project(
        name="Object A",
        address="Street 1",
        type_id=ptype.id,
        creator_id=creator_id,
        status="ACTIVE",
        schedule_status="ACTIVE",
    )
    proj_b = Project(
        name="Object B",
        address="Street 2",
        type_id=ptype.id,
        creator_id=creator_id,
        status="ACTIVE",
        schedule_status="ACTIVE",
    )
    db_session.add_all([proj_a, proj_b])
    await db_session.flush()

    now = datetime.now(timezone.utc)
    sched_a = ProjectSchedule(
        project_id=proj_a.id,
        stage_name="Stage A",
        substage_name="Substage A",
        sequence_order=1,
        base_start_date=now,
        base_end_date=now + timedelta(days=5),
        status="PLANNED",
    )
    sched_b = ProjectSchedule(
        project_id=proj_b.id,
        stage_name="Stage B",
        substage_name="Substage B",
        sequence_order=1,
        base_start_date=now,
        base_end_date=now + timedelta(days=5),
        status="PLANNED",
    )
    db_session.add_all([sched_a, sched_b])
    await db_session.flush()
    return proj_a, proj_b, sched_a, sched_b


@pytest.mark.integration
async def test_healthcheck_returns_200_ok(client):
    resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "database": "ok"}


@pytest.mark.integration
async def test_public_static_mount_is_removed(client):
    storage_dir = Path(settings.STORAGE_DIR)
    storage_dir.mkdir(parents=True, exist_ok=True)
    leak_file = storage_dir / "leak.jpg"
    leak_file.write_bytes(b"secret-frame")
    try:
        resp = await client.get("/static/leak.jpg")
        assert resp.status_code == 404
    finally:
        leak_file.unlink(missing_ok=True)


@pytest.mark.integration
async def test_worker_config_get_requires_admin(client, make_user):
    for role in ("user", "foreman", "engineer"):
        u = await make_user(roles=[role])
        resp = await client.get(
            "/api/v1/monitoring/worker-config", headers=auth_headers_for(u)
        )
        assert resp.status_code == 403, f"Role '{role}' must not access worker-config"

    admin = await make_user(roles=["admin"])
    ok = await client.get(
        "/api/v1/monitoring/worker-config", headers=auth_headers_for(admin)
    )
    assert ok.status_code == 200


@pytest.mark.integration
async def test_schedule_idor_blocked_for_cross_project_start_and_complete_early(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    engineer_a = await make_user(roles=["engineer"])
    foreman_a = await make_user(roles=["foreman"])

    proj_a, _proj_b, _sched_a, sched_b = await _seed_two_projects_with_schedules(
        db_session, creator_id=admin.id
    )
    db_session.add_all(
        [
            ProjectAssignment(
                project_id=proj_a.id,
                user_id=engineer_a.id,
                role_in_project="engineer",
            ),
            ProjectAssignment(
                project_id=proj_a.id,
                user_id=foreman_a.id,
                role_in_project="foreman",
            ),
        ]
    )
    await db_session.flush()

    # Cross-project IDOR attempt: Project A URL + Project B schedule_id
    start_resp = await client.post(
        f"/api/v1/projects/{proj_a.id}/schedules/{sched_b.id}/start",
        headers=auth_headers_for(foreman_a),
    )
    assert start_resp.status_code == 404

    complete_resp = await client.post(
        f"/api/v1/projects/{proj_a.id}/schedules/{sched_b.id}/complete-early",
        json={
            "actual_end_date": datetime.now(timezone.utc).isoformat(),
            "foreman_comment": "IDOR attempt",
        },
        headers=auth_headers_for(engineer_a),
    )
    assert complete_resp.status_code == 404

    # Verify Project B's schedule was not modified
    await db_session.refresh(sched_b)
    assert sched_b.status == "PLANNED"
    assert sched_b.actual_start_date is None
    assert sched_b.actual_end_date is None


@pytest.mark.integration
async def test_camera_create_rejects_lfi_and_ssrf_urls(client, db_session, make_user):
    admin = await make_user(roles=["admin"])
    proj_a, _, _, _ = await _seed_two_projects_with_schedules(
        db_session, creator_id=admin.id
    )
    headers = auth_headers_for(admin)

    for bad_url in (
        "/app/.env",
        "file:///etc/passwd",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/stream.jpg",
    ):
        resp = await client.post(
            f"/api/v1/projects/{proj_a.id}/cameras",
            json={"stream_url": bad_url},
            headers=headers,
        )
        assert resp.status_code == 400, f"Unsafe URL '{bad_url}' should be rejected"

    good = await client.post(
        f"/api/v1/projects/{proj_a.id}/cameras",
        json={"stream_url": "http://mock_camera:8081/camera/1/frame"},
        headers=headers,
    )
    assert good.status_code == 201
    camera_id = good.json()["id"]

    # PATCH /cameras/{camera_id} must enforce the same LFI/SSRF validation
    for bad_url in (
        "/app/.env",
        "http://169.254.169.254/latest/meta-data/",
        "http://2130706433/frame.jpg",
    ):
        patch_resp = await client.patch(
            f"/api/v1/cameras/{camera_id}",
            json={"stream_url": bad_url},
            headers=headers,
        )
        assert patch_resp.status_code == 400, f"Unsafe PATCH URL '{bad_url}' should be rejected"


@pytest.mark.integration
async def test_creator_id_rbac_unified_across_alerts_and_cameras(
    client, db_session, make_user
):
    creator = await make_user(roles=["engineer"])
    outsider = await make_user(roles=["engineer"])

    proj_a, _, _, _ = await _seed_two_projects_with_schedules(
        db_session, creator_id=creator.id
    )
    creator_headers = auth_headers_for(creator)
    outsider_headers = auth_headers_for(outsider)

    # Creator (without explicit ProjectAssignment) can read project alerts and manage cameras
    assert (
        await client.get(
            f"/api/v1/alerts?project_id={proj_a.id}", headers=creator_headers
        )
    ).status_code == 200
    assert (
        await client.get(
            f"/api/v1/alerts/active?project_id={proj_a.id}", headers=creator_headers
        )
    ).status_code == 200

    created_cam = await client.post(
        f"/api/v1/projects/{proj_a.id}/cameras",
        json={"stream_url": "http://mock_camera:8081/cam-creator"},
        headers=creator_headers,
    )
    assert created_cam.status_code == 201
    cam_id = created_cam.json()["id"]

    # Outsider engineer (not creator, not assigned) is forbidden from alerts and camera mutations
    assert (
        await client.get(
            f"/api/v1/alerts?project_id={proj_a.id}", headers=outsider_headers
        )
    ).status_code == 403
    assert (
        await client.get(
            f"/api/v1/alerts/active?project_id={proj_a.id}", headers=outsider_headers
        )
    ).status_code == 403
    assert (
        await client.patch(
            f"/api/v1/cameras/{cam_id}",
            json={"is_active": False},
            headers=outsider_headers,
        )
    ).status_code == 403
    assert (
        await client.delete(f"/api/v1/cameras/{cam_id}", headers=outsider_headers)
    ).status_code == 403

    # Creator can patch and delete their own project's camera
    assert (
        await client.patch(
            f"/api/v1/cameras/{cam_id}",
            json={"is_active": False},
            headers=creator_headers,
        )
    ).status_code == 200
    assert (
        await client.delete(f"/api/v1/cameras/{cam_id}", headers=creator_headers)
    ).status_code == 200


def test_settings_rejects_wildcard_cors_origin():
    from pydantic import ValidationError
    from app.core.config import Settings

    with pytest.raises(ValidationError):
        Settings(CORS_ORIGINS=["*"])


@pytest.mark.integration
async def test_pagination_bounds_enforced_across_list_endpoints(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    proj_a, _, _, _ = await _seed_two_projects_with_schedules(
        db_session, creator_id=admin.id
    )
    headers = auth_headers_for(admin)

    bad_urls = [
        "/api/v1/projects?limit=0",
        "/api/v1/projects?limit=201",
        "/api/v1/projects?offset=-1",
        "/api/v1/alerts?limit=500",
        "/api/v1/alerts?offset=-2",
        f"/api/v1/projects/{proj_a.id}/audit-trail?limit=250",
        f"/api/v1/projects/{proj_a.id}/interval-analytics?limit=0",
        f"/api/v1/projects/{proj_a.id}/interval-analytics?offset=-1",
    ]
    for url in bad_urls:
        resp = await client.get(url, headers=headers)
        assert resp.status_code == 400, f"Expected 400 for {url}, got {resp.status_code}"


@pytest.mark.integration
async def test_enum_and_literal_validation_rejects_invalid_values(
    client, db_session, make_user
):
    admin = await make_user(roles=["admin"])
    proj_a, _, sched_a, _ = await _seed_two_projects_with_schedules(
        db_session, creator_id=admin.id
    )
    headers = auth_headers_for(admin)

    bad_resolve = await client.post(
        f"/api/v1/alerts/{uuid.uuid4()}/resolve",
        json={"action_taken": "UNKNOWN_ACTION", "engineer_comment": "test"},
        headers=headers,
    )
    assert bad_resolve.status_code == 400

    bad_shift = await client.post(
        f"/api/v1/projects/{proj_a.id}/schedules/cascade-shift",
        json={
            "from_schedule_id": str(sched_a.id),
            "shift_days": 3,
            "target_timeline": "INVALID",
            "reason_comment": "test",
        },
        headers=headers,
    )
    assert bad_shift.status_code == 400

    bad_assign = await client.post(
        f"/api/v1/projects/{proj_a.id}/assignments",
        json={"user_id": str(admin.id), "role_in_project": "superadmin"},
        headers=headers,
    )
    assert bad_assign.status_code == 400


def test_get_client_ip_respects_trust_proxy_headers_setting(monkeypatch: pytest.MonkeyPatch):
    fake_request = SimpleNamespace(
        headers={"x-forwarded-for": "203.0.113.10, 10.0.0.1"},
        client=SimpleNamespace(host="127.0.0.1"),
    )

    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", False)
    assert get_client_ip(fake_request) == "127.0.0.1"

    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    assert get_client_ip(fake_request) == "203.0.113.10"

    empty_first = SimpleNamespace(
        headers={"x-forwarded-for": ", 10.0.0.1"},
        client=SimpleNamespace(host="127.0.0.1"),
    )
    assert get_client_ip(empty_first) == "127.0.0.1"
