from .common import (
    ErrorDetail,
    ErrorBody,
    ErrorResponse,
    MessageResponse,
)
from .users import (
    UserRegisterRequest,
    UserLoginRequest,
    UserRolesUpdateByEmailRequest,
    UserResponse,
    AuthResponse,
    TokenRefreshResponse,
)
from .dictionaries import (
    ProjectTypeResponse,
    EquipmentTypeResponse,
    SystemSettingsResponse,
    SystemSettingsUpdate,
)
from .projects import (
    ProjectCreate,
    ProjectUpdate,
    ProjectAssignmentCreate,
    ProjectAssignmentResponse,
    ProjectDetailResponse,
    ProjectListItemResponse,
)
from .schedules import (
    ScheduleStatusEnum,
    ApplyTemplateRequest,
    ApplyTemplateResponse,
    StageEquipmentRequirementItem,
    StageEquipmentRequirementResponse,
    StageSyncItem,
    ScheduleBulkSyncRequest,
    ScheduleResponse,
    ScheduleCompleteEarlyRequest,
    CascadeShiftRequest,
    CascadeShiftResponse,
)
from .monitoring import (
    CameraCreate,
    CameraUpdate,
    CameraResponse,
    DetectionItem,
    EmbeddingItem,
    EquipmentSummary,
    IntervalAnalyticsResponse,
    CameraSnapshotResponse,
    WorkerRuntimeConfig,
)
from .alerts import (
    AlertDetails,
    AlertTriggerRequest,
    AlertResolveRequest,
    AlertResponse,
    AlertViolationItem,
)
from .special_statuses import (
    SpecialStatusCloseRequest,
    SpecialStatusResponse,
    OrangeStatusReportCreate,
    OrangeStatusReportResponse,
)
from .analytics import (
    LiveSummaryStage,
    LiveSummaryEquipment,
    LiveSummaryResponse,
    DepartmentOverviewResponse,
    AuditTrailResponse,
)

__all__ = [
    # common
    "ErrorDetail",
    "ErrorBody",
    "ErrorResponse",
    "MessageResponse",
    # users
    "UserRegisterRequest",
    "UserLoginRequest",
    "UserRolesUpdateByEmailRequest",
    "UserResponse",
    "AuthResponse",
    "TokenRefreshResponse",
    # dictionaries
    "ProjectTypeResponse",
    "EquipmentTypeResponse",
    "SystemSettingsResponse",
    "SystemSettingsUpdate",
    # projects
    "ProjectCreate",
    "ProjectUpdate",
    "ProjectAssignmentCreate",
    "ProjectAssignmentResponse",
    "ProjectDetailResponse",
    "ProjectListItemResponse",
    # schedules
    "ScheduleStatusEnum",
    "ApplyTemplateRequest",
    "ApplyTemplateResponse",
    "StageEquipmentRequirementItem",
    "StageEquipmentRequirementResponse",
    "StageSyncItem",
    "ScheduleBulkSyncRequest",
    "ScheduleResponse",
    "ScheduleCompleteEarlyRequest",
    "CascadeShiftRequest",
    "CascadeShiftResponse",
    # monitoring
    "CameraCreate",
    "CameraUpdate",
    "CameraResponse",
    "DetectionItem",
    "EmbeddingItem",
    "EquipmentSummary",
    "IntervalAnalyticsResponse",
    "CameraSnapshotResponse",
    "WorkerRuntimeConfig",
    # alerts
    "AlertDetails",
    "AlertTriggerRequest",
    "AlertResolveRequest",
    "AlertResponse",
    "AlertViolationItem",
    # special_statuses
    "SpecialStatusCloseRequest",
    "SpecialStatusResponse",
    "OrangeStatusReportCreate",
    "OrangeStatusReportResponse",
    # analytics
    "LiveSummaryStage",
    "LiveSummaryEquipment",
    "LiveSummaryResponse",
    "DepartmentOverviewResponse",
    "AuditTrailResponse",
]
