import uuid

import pytest
from sqlalchemy import select, text

from app.db.models import User
from tests.conftest import auth_headers_for


@pytest.mark.integration
async def test_schedule_not_found_returns_domain_app_exception_directly(
    client, make_user
):
    admin = await make_user(roles=["admin"])
    missing_project_id = uuid.uuid4()

    resp = await client.get(
        f"/api/v1/projects/{missing_project_id}/schedules",
        headers=auth_headers_for(admin),
    )

    assert resp.status_code == 404
    body = resp.json()
    assert body["error"]["code"] == "PROJECT_NOT_FOUND"
    assert str(missing_project_id) in body["error"]["message"]


@pytest.mark.integration
async def test_removed_legacy_endpoints_return_404(client, make_user):
    admin = await make_user(roles=["admin"])
    headers = auth_headers_for(admin)

    resp_trigger = await client.post("/api/v1/alerts/trigger", json={}, headers=headers)
    assert resp_trigger.status_code == 404

    resp_frames = await client.get(
        f"/api/v1/projects/{uuid.uuid4()}/frames", headers=headers
    )
    assert resp_frames.status_code == 404

    resp_templates = await client.get(
        f"/api/v1/dictionaries/stage-templates?project_type_id={uuid.uuid4()}",
        headers=headers,
    )
    assert resp_templates.status_code == 404


@pytest.mark.integration
async def test_savepoint_isolation_keeps_committed_writes_inside_outer_tx(
    db_session, test_engine, make_user
):
    sentinel_email = f"savepoint-{uuid.uuid4().hex[:8]}@example.com"
    await make_user(email=sentinel_email, roles=["user"])
    await db_session.commit()

    # Visible inside the test's own session
    found_inside = await db_session.scalar(
        select(User).where(User.email == sentinel_email)
    )
    assert found_inside is not None

    # Invisible from a separate connection because commit() only released a SAVEPOINT
    async with test_engine.connect() as external_conn:
        external_count = await external_conn.scalar(
            text("SELECT count(*) FROM users WHERE email = :email"),
            {"email": sentinel_email},
        )
    assert external_count == 0
