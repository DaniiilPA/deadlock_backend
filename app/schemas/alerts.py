import uuid
from datetime import datetime
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator

AlertSeverityLiteral = Literal["YELLOW", "RED"]
AlertResolveActionLiteral = Literal["FALSE_ALARM", "PURPLE_STATUS", "ORANGE_STATUS"]


class AlertTriggerRequest(BaseModel):
    """Internal DTO used by analytics worker -> AlertService.sync_violations."""

    project_id: uuid.UUID
    schedule_id: uuid.UUID | None = None
    severity: AlertSeverityLiteral = "YELLOW"
    trigger_type: str
    trigger_frame_id: uuid.UUID | None = None
    details: dict[str, Any] | None = None
    escalation_hours: int | None = None


class AlertResolveRequest(BaseModel):
    action_taken: AlertResolveActionLiteral
    engineer_comment: str = Field(..., min_length=1, max_length=4000)
    evidence_frame_ids: list[uuid.UUID] | None = None
    target_deadline: datetime | None = None

    @field_validator("engineer_comment", mode="before")
    @classmethod
    def strip_comment(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


class AlertViolationItem(BaseModel):
    """Canonical contract for one violation inside Alert.details['violations']."""

    type: str
    severity: AlertSeverityLiteral | str
    message: str = ""
    schedule_id: str | None = None
    frame_id: str | None = None
    created_at: str | None = None
    escalate_at: str | None = None
    yellow_escalated_at: str | None = None
    is_critical_path: bool | None = None
    details: dict[str, Any] = Field(default_factory=dict)

    @field_validator("message", mode="before")
    @classmethod
    def coerce_null_message(cls, value: object) -> str:
        if value is None:
            return ""
        return str(value)

    model_config = ConfigDict(extra="allow")


class AlertDetails(BaseModel):
    """Canonical contract for Alert.details JSONB payload."""

    violations: list[AlertViolationItem] = Field(default_factory=list)
    recorded_during_special_status: Literal["PURPLE", "ORANGE"] | None = None

    model_config = ConfigDict(extra="allow")


class AlertResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    schedule_id: uuid.UUID | None
    severity: str
    trigger_type: str
    status: str
    trigger_frame_id: uuid.UUID | None = None
    details: AlertDetails | None = None
    triggered_at: datetime
    escalate_at: datetime | None = None
    yellow_escalated_to_red_at: datetime | None = None
    resolved_at: datetime | None = None

    model_config = ConfigDict(from_attributes=True)
