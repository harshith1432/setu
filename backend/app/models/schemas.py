from pydantic import BaseModel, Field, EmailStr, model_validator
from typing import Optional, List, Dict, Any
from datetime import datetime
from enum import Enum

# --- Auth & User Schemas ---
class UserRole(str, Enum):
    FARMER = "farmer"
    ADMIN = "admin"
    SUPERADMIN = "superadmin"

class UserLogin(BaseModel):
    username: str
    password: str

class GoogleAuthRequest(BaseModel):
    email: Optional[str] = None
    google_id: Optional[str] = None
    full_name: str
    phone: Optional[str] = None
    farm_name: Optional[str] = None
    region: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    shed_id: Optional[str] = None
    batch_id: Optional[str] = None
    dfl_capacity: Optional[str] = None
    breed: Optional[str] = "Double Hybrid (FC1 x FC2)"
    preferred_language: Optional[str] = "en"

class UserBase(BaseModel):
    username: Optional[str] = None
    full_name: str
    phone: str
    preferred_language: str = "kn"
    role: UserRole = UserRole.FARMER
    farm_name: str = "Green Valley Farm"
    region: str = "Local Rearing Shed"
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    batch_id: str = "SERI-2026-M04"
    dfl_capacity: str = "200 DFL"
    breed: str = "Double Hybrid (FC1 x FC2)"
    shed_id: Optional[str] = "shed_01"
    whatsapp_number: Optional[str] = None
    whatsapp_verified: bool = False
    current_stage: Optional[int] = 3

class UserCreate(UserBase):
    password: str
    confirm_password: Optional[str] = None
    email: Optional[str] = None
    terms_accepted: Optional[bool] = False

class UserUpdate(BaseModel):
    full_name: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    official_email: Optional[str] = None
    preferred_language: Optional[str] = None
    farm_name: Optional[str] = None
    region: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    batch_id: Optional[str] = None
    dfl_capacity: Optional[str] = None
    breed: Optional[str] = None
    shed_id: Optional[str] = None
    whatsapp_number: Optional[str] = None
    whatsapp_verified: Optional[bool] = None
    current_stage: Optional[int] = None

UserProfileUpdate = UserUpdate

class UserOut(BaseModel):
    id: str
    username: str
    full_name: str
    phone: str
    whatsapp_number: Optional[str] = None
    whatsapp_verified: bool = False
    preferred_language: str = "kn"
    role: str = "farmer"
    farm_name: Optional[str] = "Green Valley Sericulture Farm"
    region: Optional[str] = "Local Rearing Shed"
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    shed_id: Optional[str] = "shed_01"
    batch_id: Optional[str] = "SERI-2026-M04"
    dfl_capacity: Optional[str] = "200 DFL"
    breed: Optional[str] = "Double Hybrid (FC1 x FC2)"
    is_active: Optional[bool] = True
    created_at: Optional[datetime] = None
    current_stage: Optional[int] = 3
    official_email: Optional[str] = None
    email: Optional[str] = None
    access_scope: Optional[str] = "GLOBAL"
    must_change_password: bool = False
    allowed_dashboards: Optional[List[str]] = None
    permissions: Optional[List[str]] = None
    organization_id: Optional[str] = "default_org"

    class Config:
        from_attributes = True

class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"
    session_id: Optional[str] = None
    must_change_password: bool = False
    user: UserOut

class FirstLoginResetPasswordRequest(BaseModel):
    new_password: str
    confirm_password: Optional[str] = None

# --- Environmental & Control Schemas ---
class ActuatorStates(BaseModel):
    cooler: bool = False
    motor: bool = False
    fan: bool = False
    heater: bool = False
    light: bool = False
    light_brightness: int = 0  # 0 to 100% PWM dimming

class TelemetryPayload(BaseModel):
    shed_id: str
    temperature: float = Field(..., ge=0.0, le=60.0)
    humidity: float = Field(..., ge=0.0, le=100.0)
    air_quality: Optional[float] = Field(88.0, ge=0.0, le=100.0)  # 0-100% index (safe > 80%, CO2 < 1%)
    light_lux: Optional[float] = Field(22.0, ge=0.0, le=500.0)    # Research target 15-30 Lux
    outside_temperature: Optional[float] = 34.0
    outside_humidity: Optional[float] = 55.0
    timestamp: Optional[datetime] = None

    # Distributed IoT Enterprise Extensions
    event_id: Optional[str] = None
    sequence_number: Optional[int] = None
    device_id: Optional[str] = None
    measured_at: Optional[datetime] = None
    firmware_version: Optional[str] = "1.0.0"
    schema_version: Optional[str] = "1.0"
    quality_status: Optional[str] = "GOOD"

    # Boards that apply the thresholds themselves report what they actually switched,
    # plus sensor health and derived values (dew point, VPD, ...).
    edge_control: bool = False
    actuators: Optional[ActuatorStates] = None
    metrics: Optional[Dict[str, Any]] = None

class TelemetryBatchPayload(BaseModel):
    items: List[TelemetryPayload]

class SetpointsUpdate(BaseModel):
    is_auto_mode: bool = True
    is_advanced_mode: Optional[bool] = False
    temp_target: Optional[float] = Field(26.0, ge=15.0, le=40.0)
    humidity_target: Optional[float] = Field(75.0, ge=30.0, le=99.0)
    air_quality_target: Optional[float] = Field(80.0, ge=40.0, le=100.0)
    light_lux_target: Optional[float] = Field(25.0, ge=5.0, le=100.0)
    light_brightness: Optional[int] = Field(None, ge=0, le=100)

class ManualActuatorOverride(BaseModel):
    actuator: str  # "cooler", "fan", "heater", "light", "light_brightness"
    state: bool = False
    value: Optional[int] = None  # for light_brightness PWM 0-100

class DeviceStateSyncPayload(BaseModel):
    device_id: Optional[str] = None
    command_id: Optional[str] = None
    status: Optional[str] = "APPLIED"
    error_message: Optional[str] = None
    is_auto_mode: Optional[bool] = None
    cooler: Optional[bool] = None
    motor: Optional[bool] = None
    fan: Optional[bool] = None
    heater: Optional[bool] = None
    light: Optional[bool] = None
    light_brightness: Optional[int] = Field(None, ge=0, le=100)
    applied_state: Optional[Dict[str, Any]] = None
    temperature: Optional[float] = Field(None, ge=0.0, le=60.0)
    humidity: Optional[float] = Field(None, ge=0.0, le=100.0)
    air_quality: Optional[float] = Field(None, ge=0.0, le=100.0)
    light_lux: Optional[float] = Field(None, ge=0.0, le=500.0)
    outside_temperature: Optional[float] = None
    outside_humidity: Optional[float] = None
    sequence_number: Optional[int] = None

    model_config = {"extra": "allow"}

# --- Command Lifecycle Schemas ---
class CommandStatus(str, Enum):
    REQUESTED = "REQUESTED"
    AUTHORIZED = "AUTHORIZED"
    QUEUED = "QUEUED"
    SENT = "SENT"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    APPLIED = "APPLIED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    FAILED = "FAILED"

class DeviceCommandCreate(BaseModel):
    device_id: str
    command_type: str  # "SET_ACTUATOR", "SET_SETPOINTS", "REBOOT", "CALIBRATE"
    command_payload: Dict[str, Any]
    expires_in_seconds: int = 300
    correlation_id: Optional[str] = None

class DeviceCommandAck(BaseModel):
    command_id: str
    device_id: str
    status: CommandStatus  # ACKNOWLEDGED, APPLIED, REJECTED, FAILED
    error_message: Optional[str] = None
    applied_state: Optional[Dict[str, Any]] = None

class DeviceCommandOut(BaseModel):
    command_id: str
    device_id: str
    shed_id: str
    requested_by: str
    command_type: str
    command_payload: Dict[str, Any]
    status: CommandStatus
    created_at: datetime
    expires_at: datetime
    correlation_id: Optional[str] = None
    acknowledged_at: Optional[datetime] = None
    applied_at: Optional[datetime] = None
    error_message: Optional[str] = None

# --- Device Registry Schemas ---
class DeviceRegistration(BaseModel):
    device_id: str
    shed_id: str
    device_name: Optional[str] = None
    firmware_version: Optional[str] = "1.0.0"
    device_key: Optional[str] = None

class GrowthStageInfo(BaseModel):
    stage_number: int  # 1 to 5
    name: str
    days_range: str
    temp_min: float
    temp_max: float
    hum_min: float
    hum_max: float
    recommendation: str

class AIExplanation(BaseModel):
    why_text: str
    current_action: str
    target_description: str
    bullet_points: List[str]
    language: str

class ShedOverview(BaseModel):
    shed_id: str
    farm_name: str
    region: str
    overall_status: str  # "IDEAL", "TOO_WARM", "TOO_COOL", "CRITICAL"
    status_headline: str
    status_subline: str
    current_stage: int
    stage_name: str
    indoor_temp: float
    indoor_humidity: float
    indoor_air_quality: float = 88.0
    indoor_light_lux: float = 22.0
    outside_temp: float
    outside_humidity: float
    actuators: ActuatorStates
    is_auto_mode: bool
    is_advanced_mode: bool = False
    temp_target: float
    humidity_target: float
    air_quality_target: float = 80.0
    light_lux_target: float = 25.0
    photoperiod_mode: str = "DAY"  # "DAY", "NIGHT", "SPINNING"
    assigned_device_id: Optional[str] = None
    device_online: bool = False
    assignment_status: str = "UNASSIGNED"
    last_updated: datetime
    # Live extras from the board; empty when it has not reported recently.
    metrics: Dict[str, Any] = Field(default_factory=dict)
    edge_control: bool = False


# ==============================================================================
# ENTERPRISE ORGANIZATIONS, DEPARTMENTS, ROLES & EMPLOYEES SCHEMAS
# ==============================================================================

# Organization schemas removed

class DepartmentCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=128)
    code: str = Field(..., min_length=2, max_length=64)
    description: Optional[str] = None
    head_id: Optional[str] = None
    status: Optional[str] = "ACTIVE"

class DepartmentUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    head_id: Optional[str] = None
    status: Optional[str] = None

class CustomRoleCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=128)
    code: str = Field(..., min_length=2, max_length=64)
    description: Optional[str] = None
    permissions: List[str] = Field(default_factory=list)
    allowed_dashboards: List[str] = Field(default_factory=list)
    organization_id: Optional[str] = "default_org"
    status: Optional[str] = "ACTIVE"

class CustomRoleUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    permissions: Optional[List[str]] = None
    allowed_dashboards: Optional[List[str]] = None
    organization_id: Optional[str] = None
    status: Optional[str] = None

class RoleDashboardUpdate(BaseModel):
    allowed_dashboards: List[str] = Field(default_factory=list)

class EmployeeCreate(BaseModel):
    official_email: str = Field(..., min_length=5, max_length=255)
    full_name: str = Field(..., min_length=2, max_length=128)
    employee_id: Optional[str] = None
    employee_code: Optional[str] = None
    phone: Optional[str] = "+91 98000 00000"
    department_id: Optional[str] = None
    designation: Optional[str] = "Operations Staff"
    reporting_manager_id: Optional[str] = None
    role_code: Optional[str] = "technician"
    role_id: Optional[str] = None
    access_scope: Optional[str] = "GLOBAL"
    assigned_resources: Optional[Dict[str, Any]] = None
    send_invitation: Optional[bool] = True
    password: Optional[str] = None
    initial_password: Optional[str] = None
    assigned_area: Optional[str] = "Bengaluru"
    latitude: Optional[float] = None
    longitude: Optional[float] = None

    @model_validator(mode="before")
    @classmethod
    def check_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if not data.get("employee_id") and data.get("employee_code"):
                data["employee_id"] = data["employee_code"]
            if not data.get("role_code") and data.get("role_id"):
                data["role_code"] = data["role_id"]
            if not data.get("initial_password") and data.get("password"):
                data["initial_password"] = data["password"]
            elif not data.get("initial_password"):
                from app.core.config import settings
                data["initial_password"] = getattr(settings, "DEFAULT_NEW_USER_PASSWORD", "") or None
        return data

class EmployeeUpdate(BaseModel):
    full_name: Optional[str] = None
    phone: Optional[str] = None
    department_id: Optional[str] = None
    designation: Optional[str] = None
    reporting_manager_id: Optional[str] = None
    role_code: Optional[str] = None
    access_scope: Optional[str] = None
    assigned_resources: Optional[Dict[str, Any]] = None

class EmployeeStatusUpdate(BaseModel):
    status: str = Field(..., pattern="^(ACTIVE|SUSPENDED|PENDING_ACTIVATION)$")

class InvitationAccept(BaseModel):
    password: str = Field(..., min_length=8)
    mfa_enabled: Optional[bool] = False


class OrganizationCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=255)
    code: str = Field(..., min_length=2, max_length=64)
    domain: Optional[str] = None
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    address: Optional[str] = None
    subscription_tier: str = "ENTERPRISE"
    max_users: int = 100
    max_sheds: int = 50

class OrganizationUpdate(BaseModel):
    name: Optional[str] = None
    domain: Optional[str] = None
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    address: Optional[str] = None
    subscription_tier: Optional[str] = None
    max_users: Optional[int] = None
    max_sheds: Optional[int] = None

class OrganizationStatusUpdate(BaseModel):
    status: str
