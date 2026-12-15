import uuid
from datetime import datetime
from typing import Any
from pydantic import BaseModel, ConfigDict, Field


class LiveSummaryStage(BaseModel):
    name: str
    days_current: int
    days_total_stage: int
    days_remaining: int
    progress_status: str


class LiveSummaryEquipment(BaseModel):
    required_total: int
    detected_total: int
    active_count: int
    idle_count: int


class LiveSummaryResponse(BaseModel):
    project_name: str
    physical_progress_percent: float
    time_elapsed_percent: float
    alert_level: str
    special_status: str
    special_status_deadline: datetime | None = None
    current_stage: LiveSummaryStage | None = None
    equipment_realtime: LiveSummaryEquipment


class DepartmentOverviewResponse(BaseModel):
    total_projects: int
    green_count: int
    yellow_count: int
    red_count: int
    purple_count: int
    orange_count: int
    total_idle_hours: float
    critical_contractors: list[dict[str, Any]] = Field(default_factory=list)


class AuditTrailResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    user_id: uuid.UUID | None
    user_email: str | None = None
    action_type: str
    old_values: dict[str, Any] | None = None
    new_values: dict[str, Any] | None = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)
