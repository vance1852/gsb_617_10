"""数据库模型。

业务主题：新能源物流车换电站运营管理。
"""
from datetime import datetime

from sqlalchemy import (
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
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
    # 地理位置（经纬度）与电池充电时长（分钟）
    longitude = Column(Float, nullable=False, default=0.0)
    latitude = Column(Float, nullable=False, default=0.0)
    charge_duration = Column(Integer, nullable=False, default=60)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    swaps = relationship("SwapRecord", back_populates="station")
    reservations = relationship("Reservation", back_populates="station")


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


RESERVATION_STATUSES = ("reserved", "completed", "cancelled", "expired")
RESERVATION_TERMINAL_STATUSES = ("completed", "cancelled", "expired")


class Reservation(Base):
    """换电预约。

    一次预约占用一块电池的时间窗为：
        [planned_start_time, planned_start_time + service_duration + station.charge_duration)
    在该时间窗内，该站点的并发预约数不能超过 battery_ready。
    """

    __tablename__ = "reservations"

    id = Column(Integer, primary_key=True, index=True)
    vehicle_id = Column(Integer, ForeignKey("vehicles.id"), nullable=False, index=True)
    station_id = Column(Integer, ForeignKey("stations.id"), nullable=False, index=True)
    # 计划开始换电时间
    planned_start_time = Column(DateTime, nullable=False, index=True)
    # 换电服务时长（分钟）
    service_duration = Column(Integer, nullable=False, default=30)
    # 预约时的计划换电后电量
    planned_soc_after = Column(Float, nullable=False, default=100.0)
    # 预约状态：reserved / completed / cancelled / expired
    status = Column(String(16), nullable=False, default="reserved", index=True)
    # 核销后关联的换电记录
    swap_record_id = Column(Integer, ForeignKey("swap_records.id"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    completed_at = Column(DateTime, nullable=True)
    cancelled_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=True)

    vehicle = relationship("Vehicle")
    station = relationship("Station", back_populates="reservations")
    swap_record = relationship("SwapRecord")

    @property
    def occupancy_end(self):
        """占用截止时间 = 计划开始 + 服务时长 + 站点充电时长。"""
        from datetime import timedelta
        return self.planned_start_time + timedelta(
            minutes=self.service_duration + (self.station.charge_duration if self.station else 60)
        )


class WaitlistEntry(Base):
    """候补队列条目（不占容量，按先来先到转正）。"""

    __tablename__ = "waitlist"

    id = Column(Integer, primary_key=True, index=True)
    vehicle_id = Column(Integer, ForeignKey("vehicles.id"), nullable=False, index=True)
    station_id = Column(Integer, ForeignKey("stations.id"), nullable=False, index=True)
    planned_start_time = Column(DateTime, nullable=False, index=True)
    service_duration = Column(Integer, nullable=False, default=30)
    planned_soc_after = Column(Float, nullable=False, default=100.0)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    # 转正后关联的预约
    reservation_id = Column(Integer, ForeignKey("reservations.id"), nullable=True)

    vehicle = relationship("Vehicle")
    station = relationship("Station")
    reservation = relationship("Reservation")
