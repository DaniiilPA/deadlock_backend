from collections.abc import AsyncGenerator, Callable, Coroutine
from datetime import datetime
import os
from pathlib import Path
import subprocess
import sys
from typing import TYPE_CHECKING, Any
import uuid

# Ensure valid JWT_SECRET_KEY exists even in environments without a .env file
os.environ.setdefault(
    "JWT_SECRET_KEY",
    "pytest-ephemeral-secret-key-at-least-32-bytes-long-000000",
)

import pytest
import pytest_asyncio

if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
    from app.db.models import User

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _assert_safe_test_db_url(url: str) -> None:
    from sqlalchemy.engine import make_url

    parsed = make_url(url)
    db_name = parsed.database or ""
    if not db_name.endswith("_test"):
        raise RuntimeError(
            f"Refusing to run tests against non-test database '{db_name}'. "
            "TEST_DATABASE_URL must point to a database ending with '_test'."
        )


@pytest.fixture(scope="session")
def migrated_test_db() -> str:
    """Apply Alembic migrations once per session against the isolated *_test database."""
    from app.core.config import settings

    test_url = settings.TEST_DATABASE_URL
    _assert_safe_test_db_url(test_url)

    env = os.environ.copy()
    env["ALEMBIC_DATABASE_URL"] = test_url

    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(BACKEND_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        from sqlalchemy.engine import make_url

        safe_url = make_url(test_url).render_as_string(hide_password=True)
        raise RuntimeError(
            "Failed to run 'alembic upgrade head' against TEST_DATABASE_URL "
            f"({safe_url}). Ensure PostgreSQL is running and database exists.\n"
            f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )
    return test_url


@pytest_asyncio.fixture(scope="session")
async def test_engine(migrated_test_db: str) -> AsyncGenerator["AsyncEngine", None]:
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    engine = create_async_engine(migrated_test_db, poolclass=NullPool)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def db_session(test_engine: "AsyncEngine") -> AsyncGenerator["AsyncSession", None]:
    """Per-test AsyncSession isolated via outer transaction + SAVEPOINT rollback."""
    from sqlalchemy.ext.asyncio import AsyncSession

    async with test_engine.connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(
            bind=connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        try:
            yield session
        finally:
            await session.close()
            if transaction.is_active:
                await transaction.rollback()


@pytest.fixture
def test_app(db_session: "AsyncSession", tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from app.core.config import settings
    from app.db.session import get_db
    from app.main import create_app

    monkeypatch.setattr(settings, "STORAGE_DIR", str(tmp_path / "storage"))
    application = create_app(enable_scheduler=False, check_db_on_startup=False)

    async def _override_get_db() -> AsyncGenerator["AsyncSession", None]:
        yield db_session

    application.dependency_overrides[get_db] = _override_get_db
    try:
        yield application
    finally:
        application.dependency_overrides.clear()


@pytest_asyncio.fixture
async def client(test_app) -> AsyncGenerator["AsyncClient", None]:
    from httpx import ASGITransport, AsyncClient

    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="https://test") as ac:
        yield ac


@pytest.fixture
def make_user(
    db_session: "AsyncSession",
) -> Callable[..., Coroutine[Any, Any, "User"]]:
    from app.core.security import hash_password
    from app.db.models import User

    async def _factory(
        *,
        email: str | None = None,
        password: str = "TestPass123!",
        roles: list[str] | None = None,
        first_name: str = "Test",
        last_name: str = "User",
        deleted_at: datetime | None = None,
    ) -> User:
        user = User(
            email=email or f"user_{uuid.uuid4().hex[:8]}@example.com",
            password_hash=hash_password(password),
            first_name=first_name,
            last_name=last_name,
            roles=roles if roles is not None else ["user"],
            deleted_at=deleted_at,
        )
        db_session.add(user)
        await db_session.flush()
        return user

    return _factory


def auth_headers_for(user: "User") -> dict[str, str]:
    from app.core.security import create_access_token

    token = create_access_token(str(user.id), list(user.roles))
    return {"Authorization": f"Bearer {token}"}
