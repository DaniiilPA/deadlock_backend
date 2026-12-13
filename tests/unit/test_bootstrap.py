import importlib
from pathlib import Path
import sys
from unittest.mock import patch
import uuid

from pydantic import ValidationError
import pytest

from app.core.config import Settings, settings
from app.core.security import create_access_token, decode_access_token
from tests.conftest import _assert_safe_test_db_url


@pytest.mark.parametrize(
    "bad_secret",
    [
        "short",
        "super-secret-key-change-in-production-min-32-chars",
        "replace-with-a-strong-random-secret-key-at-least-32-chars",
    ],
)
def test_settings_rejects_weak_jwt_secret(bad_secret: str):
    with pytest.raises(ValidationError):
        Settings(JWT_SECRET_KEY=bad_secret)


def test_assert_safe_test_db_url_blocks_non_test_db():
    _assert_safe_test_db_url("postgresql+asyncpg://postgres:pwd@localhost:5432/app_db_test")

    with pytest.raises(RuntimeError, match="non-test database"):
        _assert_safe_test_db_url("postgresql+asyncpg://postgres:pwd@localhost:5432/app_db")


def test_jwt_access_token_roundtrip():
    uid = str(uuid.uuid4())
    token = create_access_token(uid, ["engineer"])
    payload = decode_access_token(token)
    assert payload["sub"] == uid
    assert payload["roles"] == ["engineer"]
    assert payload["type"] == "access"


async def test_create_app_factory_without_scheduler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Import before patching STORAGE_DIR so module-level singleton `app` is not bound to tmp_path
    import app.main as main_module

    monkeypatch.setattr(settings, "STORAGE_DIR", str(tmp_path / "storage"))
    app_instance = main_module.create_app(enable_scheduler=False, check_db_on_startup=False)
    openapi_paths = set(app_instance.openapi()["paths"].keys())
    assert "/api/v1/auth/login" in openapi_paths
    assert "/api/v1/projects" in openapi_paths

    with (
        patch.object(main_module, "start_scheduler") as mock_start,
        patch.object(main_module, "stop_scheduler") as mock_stop,
        patch.object(main_module, "engine") as mock_engine,
    ):
        async with app_instance.router.lifespan_context(app_instance):
            pass

        mock_start.assert_not_called()
        mock_stop.assert_not_called()
        mock_engine.begin.assert_not_called()
        mock_engine.dispose.assert_not_called()


def test_vision_module_does_not_instantiate_ml_pipeline_on_import():
    previous = sys.modules.pop("app.tasks.vision", None)
    vision_module = None
    try:
        with patch("app.ml.model.ModelPipeline") as mock_pipeline_cls:
            vision_module = importlib.import_module("app.tasks.vision")
            mock_pipeline_cls.assert_not_called()

            instance_1 = vision_module.get_ml_pipeline()
            instance_2 = vision_module.get_ml_pipeline()
            mock_pipeline_cls.assert_called_once()
            assert instance_1 is instance_2
    finally:
        if vision_module is not None:
            vision_module._ml_pipeline = None
        sys.modules.pop("app.tasks.vision", None)
        if previous is not None:
            sys.modules["app.tasks.vision"] = previous
