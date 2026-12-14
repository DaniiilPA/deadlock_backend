import uuid
from datetime import datetime
from typing import Any
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.url_safety import validate_camera_stream_url


class DetectionItem(BaseModel):
    """Canonical contract for a single YOLO detection written to CameraFrameAnalysis.detection_result."""

    idx: int = Field(..., ge=0)
    class_name: str = Field(..., alias="class", min_length=1)
    confidence: float = Field(..., ge=0.0, le=1.0)
    bbox: list[int] = Field(..., min_length=4, max_length=4)

    model_config = ConfigDict(populate_by_name=True)


class EmbeddingItem(BaseModel):
    """Canonical contract for a single ReID embedding written to CameraFrameAnalysis.embeddings_data."""

    idx: int = Field(..., ge=0)
    vector: list[float] = Field(..., min_length=1)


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


class EquipmentSummary(BaseModel):
    """Canonical contract for CameraIntervalAnalytics.equipment_summary JSONB payload."""

    required: dict[str, int] = Field(default_factory=dict)
    allowed: list[str] = Field(default_factory=list)
    detected_unique: dict[str, int] = Field(default_factory=dict)
    idle_breakdown: dict[str, int] = Field(default_factory=dict)

    model_config = ConfigDict(extra="allow")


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
    equipment_summary: EquipmentSummary | list[dict[str, Any]]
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
    detected_classes_ru: list[str] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class WorkerRuntimeConfig(BaseModel):
    capture_interval_sec: int = Field(default=3, ge=1, le=300)
    analytics_interval_sec: int = Field(default=6, ge=2, le=600)
    window_frames_count: int = Field(default=10, ge=3, le=100)
    idle_pixel_threshold: float = Field(default=15.0, ge=1.0, le=100.0)
    reid_similarity_threshold: float = Field(default=0.78, ge=0.5, le=0.99)
    frame_retention_minutes: int = Field(default=5, ge=1, le=1440)
    min_idle_duration_sec: int = Field(default=30, ge=0, le=86400)

    model_config = ConfigDict(from_attributes=True)
