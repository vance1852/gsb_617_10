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
    latitude: Optional[float] = Field(None, ge=-90, le=90)
    longitude: Optional[float] = Field(None, ge=-180, le=180)
    charging_minutes: int = Field(60, ge=0)


class StationCreate(StationBase):
    pass


class StationUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=128)
    address: Optional[str] = None
    slot_total: Optional[int] = Field(None, ge=0)
    battery_ready: Optional[int] = Field(None, ge=0)
    status: Optional[str] = Field(None, pattern="^(running|maintenance|offline)$")
    latitude: Optional[float] = Field(None, ge=-90, le=90)
    longitude: Optional[float] = Field(None, ge=-180, le=180)
    charging_minutes: Optional[int] = Field(None, ge=0)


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
    planned_start: Optional[datetime] = None
    service_minutes: int = Field(10, ge=1, le=24 * 60)
    planned_soc_after: float = Field(100.0, gt=0, le=100)
    # 容量不足时是否进入候补队列；默认 False（直接 409）
    join_waitlist: bool = False


class ReservationReschedule(BaseModel):
    planned_start: Optional[datetime] = None
    service_minutes: Optional[int] = Field(None, ge=1, le=24 * 60)
    station_id: Optional[int] = None


class ReservationComplete(BaseModel):
    soc_before: float = Field(..., ge=0, le=100)


class ReservationOut(BaseModel):
    id: int
    vehicle_id: int
    station_id: int
    station_name: Optional[str] = None
    vehicle_plate: Optional[str] = None
    planned_start: datetime
    service_minutes: int
    charging_minutes: int
    planned_soc_after: float
    status: str
    created_at: datetime
    completed_at: Optional[datetime] = None
    cancelled_at: Optional[datetime] = None
    swap_record_id: Optional[int] = None
    # 占用窗口结束时刻（含充电时长）
    hold_until: datetime

    model_config = {"from_attributes": True}


class ReservationConflict(BaseModel):
    detail: str
    earliest_available: Optional[datetime] = None


class StationRecommendation(BaseModel):
    station_id: int
    station_name: str
    available: int
    distance_km: Optional[float] = None
    score: float
    latitude: Optional[float] = None
    longitude: Optional[float] = None


class StationCapacityOut(BaseModel):
    station_id: int
    at: datetime
    battery_ready: int
    holds: int
    available: int


class TimelineSegment(BaseModel):
    start: datetime
    end: datetime
    concurrency: int


class StationTimelineOut(BaseModel):
    station_id: int
    start: datetime
    end: datetime
    battery_ready: int
    peak_concurrency: int
    segments: list[TimelineSegment]
