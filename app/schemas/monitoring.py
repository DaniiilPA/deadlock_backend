import uuid
from datetime import datetime
from typing import Any
from pydantic import BaseModel, ConfigDict, field_validator

from app.core.url_safety import validate_camera_stream_url


class CameraCreate(BaseModel):
    stream_url: str

    @field_validator("stream_url")
    @classmethod
    def check_stream_url(cls, value: str) -> str:
        return validate_camera_stream_url(value, resolve_dns=False)


class CameraUpdate(BaseModel):
    stream_url: str | None = None
    is_active: bool | None = None

    @field_validator("stream_url")
    @classmethod
    def check_stream_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_camera_stream_url(value, resolve_dns=False)


class CameraResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    stream_url: str
    is_active: bool
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class IntervalAnalyticsResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    schedule_id: uuid.UUID | None
    camera_id: uuid.UUID | None
    interval_start: datetime
    interval_end: datetime
    compliance_status: str
    active_equipment_count: int
    idle_equipment_count: int
    required_equipment_count: int
    equipment_summary: dict[str, Any] | list[dict[str, Any]]
    notes: str | None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class CameraSnapshotResponse(BaseModel):
    camera_id: uuid.UUID
    stream_url: str
    is_active: bool
    captured_at: datetime | None = None
    raw_image_base64: str | None = None
    annotated_image_base64: str | None = None
    detection_count: int = 0
    detected_classes_ru: list[str] = []

    model_config = ConfigDict(from_attributes=True)
