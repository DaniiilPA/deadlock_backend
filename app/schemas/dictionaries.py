import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pydantic import BaseModel, ConfigDict, Field, field_validator


class ProjectTypeResponse(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    description: str | None = None
    is_active: bool

    model_config = ConfigDict(from_attributes=True)


class EquipmentTypeResponse(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    ml_class_names: list[str]
    is_active: bool

    model_config = ConfigDict(from_attributes=True)


class SystemSettingsResponse(BaseModel):
    yellow_to_red_timeout_hours: int
    idle_threshold_minutes: int
    frame_retention_days: int
    work_day_start_hour: int = 7
    work_day_end_hour: int = 22
    site_timezone: str = "Europe/Moscow"

    model_config = ConfigDict(from_attributes=True)


class SystemSettingsUpdate(BaseModel):
    yellow_to_red_timeout_hours: int = Field(default=48, ge=1, le=720)
    idle_threshold_minutes: int = Field(default=30, ge=1, le=1440)
    frame_retention_days: int = Field(default=7, ge=1, le=365)
    work_day_start_hour: int | None = Field(default=None, ge=0, le=23)
    work_day_end_hour: int | None = Field(default=None, ge=0, le=23)
    site_timezone: str | None = Field(default=None, min_length=1, max_length=64)

    @field_validator("site_timezone")
    @classmethod
    def validate_site_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        tz = value.strip()
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
            raise ValueError(f"Неизвестный часовой пояс IANA: '{value}'") from exc
        return tz
