from datetime import datetime
from typing import Literal
import uuid
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

UserRoleLiteral = Literal["admin", "engineer", "foreman", "user"]
MAX_BCRYPT_PASSWORD_BYTES = 72


def _normalize_email(value: str) -> str:
    return value.strip().lower()


def _validate_bcrypt_password_length(value: str) -> str:
    if len(value.encode("utf-8")) > MAX_BCRYPT_PASSWORD_BYTES:
        raise ValueError(f"Пароль не может превышать {MAX_BCRYPT_PASSWORD_BYTES} байт")
    return value


class UserRegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=8)
    first_name: str = Field(..., min_length=1, max_length=127)
    last_name: str = Field(..., min_length=1, max_length=127)

    @field_validator("first_name", "last_name", mode="before")
    @classmethod
    def strip_names(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("email", mode="after")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return _normalize_email(value)

    @field_validator("password", mode="after")
    @classmethod
    def check_password_bytes(cls, value: str) -> str:
        return _validate_bcrypt_password_length(value)


class UserLoginRequest(BaseModel):
    email: EmailStr
    password: str

    @field_validator("email", mode="after")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return _normalize_email(value)

    @field_validator("password", mode="after")
    @classmethod
    def check_password_bytes(cls, value: str) -> str:
        return _validate_bcrypt_password_length(value)


class UserRolesUpdateByEmailRequest(BaseModel):
    email: EmailStr
    roles: list[UserRoleLiteral] = Field(
        ...,
        min_length=1,
        description="Допустимые роли: admin, engineer, foreman, user",
    )

    @field_validator("email", mode="after")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return _normalize_email(value)

    @field_validator("roles", mode="after")
    @classmethod
    def deduplicate_roles(cls, value: list[UserRoleLiteral]) -> list[UserRoleLiteral]:
        return list(dict.fromkeys(value))


class UserResponse(BaseModel):
    id: uuid.UUID
    email: EmailStr
    first_name: str
    last_name: str
    roles: list[str]
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AuthResponse(BaseModel):
    access_token: str
    token_type: str = "Bearer"
    expires_in: int = 900
    user: UserResponse


class TokenRefreshResponse(BaseModel):
    access_token: str
    token_type: str = "Bearer"
    expires_in: int = 900
