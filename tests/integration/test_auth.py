import pytest

from app.core.config import settings
from tests.conftest import auth_headers_for


@pytest.mark.integration
async def test_register_normalizes_email_and_rejects_case_insensitive_duplicate(client):
    payload = {
        "email": "New.User@Example.COM",
        "password": "StrongPassword123",
        "first_name": "Ivan",
        "last_name": "Petrov",
    }
    resp = await client.post("/api/v1/auth/register", json=payload)
    assert resp.status_code == 201
    body = resp.json()
    assert body["user"]["email"] == "new.user@example.com"
    assert body["user"]["roles"] == ["user"]
    assert body["access_token"]
    assert settings.COOKIE_NAME in resp.cookies

    # Registering again with different case must return 409 EMAIL_ALREADY_EXISTS
    dup = await client.post(
        "/api/v1/auth/register",
        json={**payload, "email": "NEW.USER@example.com"},
    )
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "EMAIL_ALREADY_EXISTS"


@pytest.mark.integration
async def test_login_me_refresh_rotation_and_logout(client):
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "rotate@example.com",
            "password": "StrongPassword123",
            "first_name": "Anna",
            "last_name": "Smirnova",
        },
    )
    assert reg.status_code == 201
    initial_cookie = reg.cookies[settings.COOKIE_NAME]

    # Login with uppercase email works
    login_resp = await client.post(
        "/api/v1/auth/login",
        json={"email": "ROTATE@EXAMPLE.COM", "password": "StrongPassword123"},
    )
    assert login_resp.status_code == 200
    access_token = login_resp.json()["access_token"]
    login_cookie = login_resp.cookies[settings.COOKIE_NAME]
    assert login_cookie != initial_cookie

    # Wrong password returns 401
    bad_login = await client.post(
        "/api/v1/auth/login",
        json={"email": "rotate@example.com", "password": "WrongPassword999"},
    )
    assert bad_login.status_code == 401
    assert bad_login.json()["error"]["code"] == "INVALID_CREDENTIALS"

    # /me succeeds with access token
    me_resp = await client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {access_token}"}
    )
    assert me_resp.status_code == 200
    assert me_resp.json()["email"] == "rotate@example.com"

    # Refresh rotates refresh_token cookie over https://test
    refresh_resp = await client.post("/api/v1/auth/refresh")
    assert refresh_resp.status_code == 200
    assert refresh_resp.json()["access_token"]
    rotated_cookie = refresh_resp.cookies[settings.COOKIE_NAME]
    assert rotated_cookie != login_cookie

    # Replaying the old (pre-rotation) refresh cookie must fail with 401
    replay_resp = await client.post(
        "/api/v1/auth/refresh",
        headers={"Cookie": f"{settings.COOKIE_NAME}={login_cookie}"},
    )
    assert replay_resp.status_code == 401

    # Logout revokes active session
    client.cookies.set(settings.COOKIE_NAME, rotated_cookie)
    logout_resp = await client.post("/api/v1/auth/logout")
    assert logout_resp.status_code == 200

    # Refresh after logout fails with 401
    after_logout = await client.post("/api/v1/auth/refresh")
    assert after_logout.status_code == 401


@pytest.mark.integration
async def test_logout_all_revokes_all_sessions(client):
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "multi@example.com",
            "password": "StrongPassword123",
            "first_name": "Max",
            "last_name": "Sokolov",
        },
    )
    assert reg.status_code == 201
    cookie_1 = reg.cookies[settings.COOKIE_NAME]

    login2 = await client.post(
        "/api/v1/auth/login",
        json={"email": "multi@example.com", "password": "StrongPassword123"},
    )
    assert login2.status_code == 200
    access_token = login2.json()["access_token"]
    cookie_2 = login2.cookies[settings.COOKIE_NAME]

    res = await client.post(
        "/api/v1/auth/logout-all",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    assert res.status_code == 200

    for old_cookie in (cookie_1, cookie_2):
        check = await client.post(
            "/api/v1/auth/refresh",
            headers={"Cookie": f"{settings.COOKIE_NAME}={old_cookie}"},
        )
        assert check.status_code == 401


@pytest.mark.integration
async def test_role_management_rbac_and_validation(client, make_user):
    admin = await make_user(roles=["admin"])
    regular = await make_user(email="target@example.com", roles=["user"])

    # Non-admin cannot list users or update roles
    assert (
        await client.get("/api/v1/auth/users", headers=auth_headers_for(regular))
    ).status_code == 403
    assert (
        await client.patch(
            "/api/v1/auth/users/roles",
            json={"email": "target@example.com", "roles": ["admin"]},
            headers=auth_headers_for(regular),
        )
    ).status_code == 403

    # Invalid role is rejected with 400
    bad_role = await client.patch(
        "/api/v1/auth/users/roles",
        json={"email": "target@example.com", "roles": ["superadmin"]},
        headers=auth_headers_for(admin),
    )
    assert bad_role.status_code == 400

    # Valid roles are deduplicated and email lookup is case-insensitive
    ok = await client.patch(
        "/api/v1/auth/users/roles",
        json={"email": "TARGET@example.com", "roles": ["engineer", "engineer", "foreman"]},
        headers=auth_headers_for(admin),
    )
    assert ok.status_code == 200
    assert ok.json()["roles"] == ["engineer", "foreman"]


@pytest.mark.integration
async def test_register_rejects_whitespace_names_and_overlong_bcrypt_password(client):
    whitespace_resp = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "ws@example.com",
            "password": "StrongPassword123",
            "first_name": "   ",
            "last_name": "   ",
        },
    )
    assert whitespace_resp.status_code == 400

    overlong_pwd = "A" * 73
    long_pwd_resp = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "longpwd@example.com",
            "password": overlong_pwd,
            "first_name": "Ivan",
            "last_name": "Ivanov",
        },
    )
    assert long_pwd_resp.status_code == 400


@pytest.mark.integration
async def test_register_handles_concurrent_integrity_error_as_409(
    db_session, make_user, monkeypatch: pytest.MonkeyPatch
):
    from app.core.exceptions import EmailAlreadyExistsException
    from app.schemas import UserRegisterRequest
    from app.services.auth_service import AuthService

    await make_user(email="race@example.com", roles=["user"])
    await db_session.flush()

    service = AuthService(db_session)

    # Simulate a TOCTOU race where the pre-check returns None just before another tx inserts the same email
    async def _stale_get_by_email(email: str, include_deleted: bool = False):
        return None

    monkeypatch.setattr(service._user_repo, "get_by_email", _stale_get_by_email)

    with pytest.raises(EmailAlreadyExistsException) as exc_info:
        await service.register_user(
            UserRegisterRequest(
                email="RACE@example.com",
                password="StrongPassword123",
                first_name="Race",
                last_name="Condition",
            ),
            ip_address="127.0.0.1",
            user_agent="pytest",
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "EMAIL_ALREADY_EXISTS"


@pytest.mark.integration
async def test_cleanup_stale_refresh_tokens_deletes_expired_and_deactivated_only(
    db_session, make_user
):
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import select
    from app.db.models import RefreshToken
    from app.services.auth_service import AuthService

    now = datetime.now(timezone.utc)
    active_user = await make_user(email="active.tok@example.com", roles=["user"])
    deleted_user = await make_user(
        email="deleted.tok@example.com",
        roles=["user"],
        deleted_at=now - timedelta(days=1),
    )

    valid_token = RefreshToken(
        user_id=active_user.id,
        token_hash="hash_valid_active_token",
        expires_at=now + timedelta(days=7),
    )
    expired_token = RefreshToken(
        user_id=active_user.id,
        token_hash="hash_expired_active_token",
        expires_at=now - timedelta(minutes=5),
    )
    deactivated_user_token = RefreshToken(
        user_id=deleted_user.id,
        token_hash="hash_future_deleted_user_token",
        expires_at=now + timedelta(days=7),
    )
    db_session.add_all([valid_token, expired_token, deactivated_user_token])
    await db_session.flush()

    deleted_count = await AuthService(db_session).cleanup_stale_refresh_tokens(now=now)
    assert deleted_count >= 2

    remaining_hashes = set(
        (
            await db_session.scalars(
                select(RefreshToken.token_hash).where(
                    RefreshToken.token_hash.in_(
                        [
                            "hash_valid_active_token",
                            "hash_expired_active_token",
                            "hash_future_deleted_user_token",
                        ]
                    )
                )
            )
        ).all()
    )
    assert remaining_hashes == {"hash_valid_active_token"}

