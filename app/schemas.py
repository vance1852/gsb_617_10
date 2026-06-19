"""Pydantic 数据模型（请求体与响应体）。"""
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


# ---------- 认证 ----------
class LoginRequest(BaseModel):
    username: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserOut(BaseModel):
    id: int
    username: str
    display_name: str

    model_config = {"from_attributes": True}


# ---------- 换电站 ----------
class StationBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    address: str = ""
    slot_total: int = Field(0, ge=0)
    battery_ready: int = Field(0, ge=0)
    status: str = Field("running", pattern="^(running|maintenance|offline)$")
    longitude: float = Field(0.0, ge=-180, le=180)
    latitude: float = Field(0.0, ge=-90, le=90)
    charge_duration: int = Field(60, ge=1)


class StationCreate(StationBase):
    pass


class StationUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=128)
    address: Optional[str] = None
    slot_total: Optional[int] = Field(None, ge=0)
    battery_ready: Optional[int] = Field(None, ge=0)
    status: Optional[str] = Field(None, pattern="^(running|maintenance|offline)$")
    longitude: Optional[float] = Field(None, ge=-180, le=180)
    latitude: Optional[float] = Field(None, ge=-90, le=90)
    charge_duration: Optional[int] = Field(None, ge=1)


class StationOut(StationBase):
    id: int
    created_at: datetime

    model_config = {"from_attributes": True}


# ---------- 车辆 ----------
class VehicleBase(BaseModel):
    plate: str = Field(..., min_length=1, max_length=32)
    model: str = ""
    battery_capacity: float = Field(100.0, gt=0)
    current_soc: float = Field(100.0, ge=0, le=100)
    status: str = Field("idle", pattern="^(idle|running|charging|fault)$")


class VehicleCreate(VehicleBase):
    pass


class VehicleUpdate(BaseModel):
    plate: Optional[str] = Field(None, min_length=1, max_length=32)
    model: Optional[str] = None
    battery_capacity: Optional[float] = Field(None, gt=0)
    current_soc: Optional[float] = Field(None, ge=0, le=100)
    status: Optional[str] = Field(None, pattern="^(idle|running|charging|fault)$")


class VehicleOut(VehicleBase):
    id: int
    created_at: datetime

    model_config = {"from_attributes": True}


# ---------- 换电记录 ----------
class SwapCreate(BaseModel):
    vehicle_id: int
    station_id: int
    soc_before: float = Field(..., ge=0, le=100)
    soc_after: float = Field(100.0, ge=0, le=100)


class SwapOut(BaseModel):
    id: int
    vehicle_id: int
    station_id: int
    soc_before: float
    soc_after: float
    swapped_at: datetime
    vehicle_plate: Optional[str] = None
    station_name: Optional[str] = None

    model_config = {"from_attributes": True}


# ---------- 仪表盘 ----------
class DashboardStats(BaseModel):
    station_total: int
    station_running: int
    vehicle_total: int
    vehicle_fault: int
    swap_today: int
    battery_ready_total: int


# ---------- 换电预约 ----------
class ReservationCreate(BaseModel):
    vehicle_id: int
    station_id: int
    planned_start_time: Optional[datetime] = None
    service_duration: int = Field(30, ge=1)
    planned_soc_after: float = Field(100.0, gt=0, le=100)
    waitlist_on_conflict: bool = False


class ReservationReschedule(BaseModel):
    station_id: Optional[int] = None
    planned_start_time: Optional[datetime] = None
    service_duration: Optional[int] = Field(None, ge=1)


class ReservationComplete(BaseModel):
    soc_before: float = Field(..., ge=0, le=100)


class ReservationOut(BaseModel):
    id: int
    vehicle_id: int
    station_id: int
    vehicle_plate: Optional[str] = None
    station_name: Optional[str] = None
    planned_start_time: datetime
    service_duration: int
    planned_soc_after: float
    occupancy_end: Optional[datetime] = None
    status: str
    swap_record_id: Optional[int] = None
    created_at: datetime
    completed_at: Optional[datetime] = None
    cancelled_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class WaitlistOut(BaseModel):
    id: int
    vehicle_id: int
    station_id: int
    vehicle_plate: Optional[str] = None
    station_name: Optional[str] = None
    planned_start_time: datetime
    service_duration: int
    planned_soc_after: float
    created_at: datetime
    reservation_id: Optional[int] = None

    model_config = {"from_attributes": True}


class CapacityInfo(BaseModel):
    station_id: int
    at_time: datetime
    battery_ready: int
    active_reservations: int
    available: int


class RecommendStation(BaseModel):
    station_id: int
    station_name: str
    address: str
    longitude: float
    latitude: float
    available: int
    distance_km: float
    score: float


class TimelineEvent(BaseModel):
    start: datetime
    end: datetime
    reservation_id: int
    vehicle_id: int


class TimelineResponse(BaseModel):
    station_id: int
    start: datetime
    end: datetime
    events: list[TimelineEvent]
    peak_concurrency: int
    battery_ready: int


class EarliestAvailable(BaseModel):
    station_id: int
    earliest_start: datetime
    available: int
