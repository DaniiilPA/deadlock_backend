from pathlib import Path
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parents[2]
_DISALLOWED_JWT_SECRETS = {
    "super-secret-key-change-in-production-min-32-chars",
    "replace-with-a-strong-random-secret-key-at-least-32-chars",
}


class Settings(BaseSettings):
    # Приложение
    APP_NAME: str = "Auth Service"
    DEBUG: bool = False

    # JWT
    JWT_SECRET_KEY: str = Field(..., min_length=32)
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_SECONDS: int = 900

    # Refresh Token & Cookies
    REFRESH_TOKEN_EXPIRE_SECONDS: int = 2592000
    COOKIE_NAME: str = "refresh_token"
    COOKIE_PATH: str = "/api/v1/auth"
    COOKIE_SECURE: bool = True
    COOKIE_SAMESITE: str = "strict"

    # База данных
    DATABASE_URL: str = "postgresql+asyncpg://user:password@localhost:5432/auth_db"
    TEST_DATABASE_URL: str = "postgresql+asyncpg://postgres:postgrespassword@localhost:5432/app_db_test"

    # Хранилище и разрешённые внутренние хосты камер
    STORAGE_DIR: str = "storage"
    ALLOWED_INTERNAL_CAMERA_HOSTS: list[str] = Field(
        default_factory=lambda: ["mock_camera", "localhost", "127.0.0.1"]
    )

    @field_validator("JWT_SECRET_KEY")
    @classmethod
    def validate_jwt_secret_key(cls, value: str) -> str:
        stripped = value.strip()
        if len(stripped) < 32:
            raise ValueError("JWT_SECRET_KEY must be at least 32 characters long")
        if stripped in _DISALLOWED_JWT_SECRETS:
            raise ValueError("JWT_SECRET_KEY must not use an insecure placeholder value")
        return stripped

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
