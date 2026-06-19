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
    charge_duration: int = Field(60, ge=0)
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    status: str = Field("running", pattern="^(running|maintenance|offline)$")


class StationCreate(StationBase):
    pass


class StationUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=128)
    address: Optional[str] = None
    slot_total: Optional[int] = Field(None, ge=0)
    battery_ready: Optional[int] = Field(None, ge=0)
    charge_duration: Optional[int] = Field(None, ge=0)
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    status: Optional[str] = Field(None, pattern="^(running|maintenance|offline)$")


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


# ---------- 换电预约 ----------
class ReservationCreate(BaseModel):
    vehicle_id: int
    station_id: int
    start_time: Optional[datetime] = None
    service_duration: int = Field(10, ge=1)
    planned_soc_after: float = Field(100.0, gt=0, le=100)
    waitlist_if_full: bool = False


class ReservationReschedule(BaseModel):
    station_id: Optional[int] = None
    start_time: Optional[datetime] = None
    service_duration: Optional[int] = Field(None, ge=1)


class ReservationComplete(BaseModel):
    soc_before: float = Field(..., ge=0, le=100)
    soc_after: Optional[float] = Field(None, ge=0, le=100)
    swapped_at: Optional[datetime] = None


class ReservationOut(BaseModel):
    id: int
    vehicle_id: int
    station_id: int
    start_time: datetime
    service_duration: int
    planned_soc_after: float
    status: str
    swap_record_id: Optional[int] = None
    waitlist_position: Optional[int] = None
    vehicle_plate: Optional[str] = None
    station_name: Optional[str] = None
    created_at: datetime
    completed_at: Optional[datetime] = None
    cancelled_at: Optional[datetime] = None
    expired_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class StationAvailability(BaseModel):
    station_id: int
    station_name: str
    available: int
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    distance_km: Optional[float] = None
    score: Optional[float] = None


class CapacityInfo(BaseModel):
    available: int
    total: int
    peak_concurrent: Optional[int] = None


class TimelineEntry(BaseModel):
    start: datetime
    end: datetime
    reservation_id: int
    vehicle_id: int


class TimelineResponse(BaseModel):
    station_id: int
    station_name: str
    start: datetime
    end: datetime
    total_capacity: int
    peak_concurrent: int
    entries: list[TimelineEntry]


class EarliestSlot(BaseModel):
    station_id: int
    station_name: str
    earliest_start: datetime


# ---------- 仪表盘 ----------
class DashboardStats(BaseModel):
    station_total: int
    station_running: int
    vehicle_total: int
    vehicle_fault: int
    swap_today: int
    battery_ready_total: int
