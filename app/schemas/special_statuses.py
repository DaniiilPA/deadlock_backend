import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any
from pydantic import BaseModel, ConfigDict, Field, field_validator


class SpecialStatusCloseRequest(BaseModel):
    close_comment: str = Field(..., min_length=1, max_length=2000)

    @field_validator("close_comment", mode="before")
    @classmethod
    def strip_close_comment(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


class SpecialStatusResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    alert_id: uuid.UUID
    type: str  # "PURPLE" или "ORANGE"
    created_by_user_id: uuid.UUID
    start_time: datetime
    target_deadline: datetime
    actual_end_time: datetime | None = None
    reason_comment: str
    close_comment: str | None = None  # Опционально (при открытии окна здесь NULL)

    model_config = ConfigDict(from_attributes=True)


class OrangeStatusReportCreate(BaseModel):
    is_plan_caught_up: bool
    time_lost_hours: Decimal = Field(
        ...,
        ge=Decimal("0"),
        le=Decimal("99999999.99"),
        decimal_places=2,
    )
    responsible_party: str | None = Field(default=None, max_length=500)
    summary_meta: dict[str, Any] = Field(default_factory=dict)

    @field_validator("responsible_party", mode="before")
    @classmethod
    def strip_responsible_party(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value


class OrangeStatusReportResponse(BaseModel):
    id: uuid.UUID
    special_status_window_id: uuid.UUID
    is_plan_caught_up: bool
    time_lost_hours: Decimal
    responsible_party: str | None
    summary_meta: dict[str, Any]
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)
