import uuid
from datetime import datetime
from enum import StrEnum
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.utils import ensure_utc


class ScheduleStatusEnum(StrEnum):
    PLANNED = "PLANNED"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    DELAYED = "DELAYED"


class ApplyTemplateRequest(BaseModel):
    start_date: datetime


class ApplyTemplateResponse(BaseModel):
    created_stages_count: int
    status: str
    message: str


class StageEquipmentRequirementItem(BaseModel):
    equipment_type: str = Field(..., min_length=1, max_length=64)
    required_count: int = Field(1, ge=1, le=1000)
    is_required: bool = True

    @field_validator("equipment_type", mode="before")
    @classmethod
    def strip_equipment_type(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


class StageEquipmentRequirementResponse(BaseModel):
    id: uuid.UUID
    schedule_id: uuid.UUID
    equipment_type: str
    required_count: int
    is_required: bool = True

    model_config = ConfigDict(from_attributes=True)


class StageSyncItem(BaseModel):
    id: uuid.UUID | None = None
    stage_name: str = Field(..., min_length=1, max_length=255)
    substage_name: str = Field(..., min_length=1, max_length=255)
    sequence_order: int = Field(..., ge=1, le=10000)
    base_start_date: datetime
    base_end_date: datetime
    is_critical_path: bool = False
    allowed_equipment: list[str] = Field(default_factory=list, max_length=100)
    equipment_requirements: list[StageEquipmentRequirementItem] = Field(
        default_factory=list, max_length=100
    )

    @field_validator("stage_name", "substage_name", mode="before")
    @classmethod
    def strip_stage_names(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value

    @model_validator(mode="after")
    def validate_date_range(self) -> "StageSyncItem":
        if ensure_utc(self.base_end_date) <= ensure_utc(self.base_start_date):
            raise ValueError("base_end_date должна быть позже base_start_date")
        return self


class ScheduleBulkSyncRequest(BaseModel):
    stages: list[StageSyncItem] = Field(..., max_length=500)


class ScheduleResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    stage_name: str
    substage_name: str
    sequence_order: int
    base_start_date: datetime
    base_end_date: datetime
    phantom_start_date: datetime | None = None
    phantom_end_date: datetime | None = None
    actual_start_date: datetime | None = None
    actual_end_date: datetime | None = None
    status: ScheduleStatusEnum
    is_critical_path: bool = False
    allowed_equipment: list[str] = Field(default_factory=list)
    alerts_and_risks: str | None = None
    equipment_requirements: list[StageEquipmentRequirementResponse] = Field(
        default_factory=list
    )

    model_config = ConfigDict(from_attributes=True)


class ScheduleCompleteEarlyRequest(BaseModel):
    actual_end_date: datetime
    foreman_comment: str = Field(..., min_length=1, max_length=2000)

    @field_validator("foreman_comment", mode="before")
    @classmethod
    def strip_foreman_comment(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


class CascadeShiftRequest(BaseModel):
    from_schedule_id: uuid.UUID
    shift_days: int = Field(..., ge=-3650, le=3650)  # < 0 опережение (влево), > 0 задержка (вправо)
    target_timeline: Literal["PHANTOM", "BASE"] = "PHANTOM"
    reason_comment: str = Field(..., min_length=1, max_length=2000)
    document_reference: str | None = Field(default=None, max_length=255)
    close_special_status: bool = False

    @field_validator("shift_days")
    @classmethod
    def reject_zero_shift(cls, value: int) -> int:
        if value == 0:
            raise ValueError("shift_days не может быть равен 0")
        return value

    @field_validator("reason_comment", mode="before")
    @classmethod
    def strip_reason_comment(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("document_reference", mode="before")
    @classmethod
    def strip_document_reference(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value


class CascadeShiftResponse(BaseModel):
    shifted_stages_count: int
    old_estimated_completion: datetime
    new_estimated_completion: datetime
    audit_trail_id: uuid.UUID
