import uuid
from pydantic import BaseModel, ConfigDict, Field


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

    model_config = ConfigDict(from_attributes=True)


class SystemSettingsUpdate(BaseModel):
    yellow_to_red_timeout_hours: int = Field(default=48, ge=1, le=720)
    idle_threshold_minutes: int = Field(default=30, ge=1, le=1440)
    frame_retention_days: int = Field(default=7, ge=1, le=365)
