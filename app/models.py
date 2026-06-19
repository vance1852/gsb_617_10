"""数据库模型。

业务主题：新能源物流车换电站运营管理。
"""
from datetime import datetime

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import relationship

from .database import Base


class User(Base):
    """后台用户（本平台只有 admin 一个管理员角色）。"""

    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(64), unique=True, nullable=False, index=True)
    password_hash = Column(String(256), nullable=False)
    display_name = Column(String(64), nullable=False, default="管理员")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class Station(Base):
    """换电站。"""

    __tablename__ = "stations"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(128), nullable=False)
    address = Column(String(256), nullable=False, default="")
    # 电池仓位总数与当前满电可换电池数
    slot_total = Column(Integer, nullable=False, default=0)
    battery_ready = Column(Integer, nullable=False, default=0)
    # 运营状态：running 运营中 / maintenance 维护中 / offline 离线
    status = Column(String(16), nullable=False, default="running")
    # 地理位置（经纬度）
    longitude = Column(Float, nullable=True)
    latitude = Column(Float, nullable=True)
    # 电池充电时长（分钟）：换下来的电池需要充多久才能再次使用
    battery_charge_duration = Column(Integer, nullable=False, default=60)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    swaps = relationship("SwapRecord", back_populates="station")
    reservations = relationship("Reservation", back_populates="station")
    waitlist_entries = relationship("WaitlistEntry", back_populates="station")


class Vehicle(Base):
    """新能源物流车。"""

    __tablename__ = "vehicles"

    id = Column(Integer, primary_key=True, index=True)
    plate = Column(String(32), unique=True, nullable=False, index=True)
    model = Column(String(64), nullable=False, default="")
    battery_capacity = Column(Float, nullable=False, default=100.0)  # kWh
    current_soc = Column(Float, nullable=False, default=100.0)  # 0-100 百分比
    # 状态：idle 空闲 / running 运营 / charging 换电中 / fault 故障
    status = Column(String(16), nullable=False, default="idle")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    swaps = relationship("SwapRecord", back_populates="vehicle")
    reservations = relationship("Reservation", back_populates="vehicle")
    waitlist_entries = relationship("WaitlistEntry", back_populates="vehicle")


class SwapRecord(Base):
    """换电记录。"""

    __tablename__ = "swap_records"

    id = Column(Integer, primary_key=True, index=True)
    vehicle_id = Column(Integer, ForeignKey("vehicles.id"), nullable=False, index=True)
    station_id = Column(Integer, ForeignKey("stations.id"), nullable=False, index=True)
    soc_before = Column(Float, nullable=False, default=0.0)
    soc_after = Column(Float, nullable=False, default=100.0)
    swapped_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)

    vehicle = relationship("Vehicle", back_populates="swaps")
    station = relationship("Station", back_populates="swaps")
    reservation = relationship("Reservation", back_populates="swap_record", uselist=False)


class Reservation(Base):
    """换电预约。"""

    __tablename__ = "reservations"

    id = Column(Integer, primary_key=True, index=True)
    vehicle_id = Column(Integer, ForeignKey("vehicles.id"), nullable=False, index=True)
    station_id = Column(Integer, ForeignKey("stations.id"), nullable=False, index=True)
    # 预约状态：reserved 预约中 / completed 已完成 / cancelled 已取消 / expired 已过期
    status = Column(String(16), nullable=False, default="reserved", index=True)
    # 计划换电后电量
    planned_soc_after = Column(Float, nullable=False, default=100.0)
    # 计划开始时间（可选，不传则为即时预约）
    planned_start_time = Column(DateTime, nullable=True, index=True)
    # 换电服务时长（分钟）
    service_duration = Column(Integer, nullable=False, default=15)
    # 占用结束时间 = planned_start_time + service_duration + station.battery_charge_duration
    occupied_until = Column(DateTime, nullable=True, index=True)
    # 核销后关联的换电记录
    swap_record_id = Column(Integer, ForeignKey("swap_records.id"), nullable=True)
    # 核销时间
    completed_at = Column(DateTime, nullable=True)
    cancelled_at = Column(DateTime, nullable=True)
    expired_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)
    # 备注
    notes = Column(Text, nullable=True)

    vehicle = relationship("Vehicle", back_populates="reservations")
    station = relationship("Station", back_populates="reservations")
    swap_record = relationship("SwapRecord", back_populates="reservation")


class WaitlistEntry(Base):
    """候补队列条目（预约满时排队等待）。"""

    __tablename__ = "waitlist"

    id = Column(Integer, primary_key=True, index=True)
    vehicle_id = Column(Integer, ForeignKey("vehicles.id"), nullable=False, index=True)
    station_id = Column(Integer, ForeignKey("stations.id"), nullable=False, index=True)
    planned_soc_after = Column(Float, nullable=False, default=100.0)
    planned_start_time = Column(DateTime, nullable=True, index=True)
    service_duration = Column(Integer, nullable=False, default=15)
    occupied_until = Column(DateTime, nullable=True)
    # 排队顺序（按创建时间先后，先来先到）
    position = Column(Integer, nullable=False, default=0)
    # 是否已转正为正式预约
    promoted = Column(Boolean, nullable=False, default=False)
    promoted_reservation_id = Column(Integer, ForeignKey("reservations.id"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)

    vehicle = relationship("Vehicle", back_populates="waitlist_entries")
    station = relationship("Station", back_populates="waitlist_entries")
