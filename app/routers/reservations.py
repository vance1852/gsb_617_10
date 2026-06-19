"""换电预约调度路由（需登录）。

设计要点：
- 一次预约会在 [planned_start, planned_start + service_minutes + station.charging_minutes) 内
  占用站点的一块电池容量。
- 同一时刻并发占用数（reserved 状态的预约）不能超过站点 battery_ready；超过则返回 409，
  并附带最早可约的时间。
- 预约可创建/查询/取消/改期/核销；终态（completed/cancelled/expired）不可再修改。
- 容量不足且 join_waitlist=True 时进入候补；任何释放容量的事件后按 FIFO 推进候补。
- 推荐：默认按可约电池数降序；若提供经纬度，按 score = available - 0.05 * distance_km 排序。
- 时间线：返回某站某段时间内每个并发段的占用数与峰值。
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import or_
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..database import get_db
from ..models import Reservation, Station, SwapRecord, Vehicle
from ..schemas import (
    ReservationComplete,
    ReservationCreate,
    ReservationOut,
    ReservationReschedule,
    StationCapacityOut,
    StationRecommendation,
    StationTimelineOut,
    TimelineSegment,
)

router = APIRouter(prefix="/api/reservations", tags=["换电预约"], dependencies=[Depends(get_current_user)])


ACTIVE_STATUSES = ("reserved", "waitlisted")
TERMINAL_STATUSES = ("completed", "cancelled", "expired")


# ---------- 工具函数 ----------
def _hold_until(r: Reservation) -> datetime:
    return r.planned_start + timedelta(minutes=r.service_minutes + r.charging_minutes)


def _to_out(r: Reservation) -> ReservationOut:
    return ReservationOut(
        id=r.id,
        vehicle_id=r.vehicle_id,
        station_id=r.station_id,
        station_name=r.station.name if r.station else None,
        vehicle_plate=r.vehicle.plate if r.vehicle else None,
        planned_start=r.planned_start,
        service_minutes=r.service_minutes,
        charging_minutes=r.charging_minutes,
        planned_soc_after=r.planned_soc_after,
        status=r.status,
        created_at=r.created_at,
        completed_at=r.completed_at,
        cancelled_at=r.cancelled_at,
        swap_record_id=r.swap_record_id,
        hold_until=_hold_until(r),
    )


def _sweep_expirations(db: Session, station_id: Optional[int] = None) -> list[Reservation]:
    """把所有窗口已结束仍处于 reserved 状态的预约置为 expired，返回被释放的列表。"""
    now = datetime.utcnow()
    q = db.query(Reservation).filter(Reservation.status == "reserved")
    if station_id is not None:
        q = q.filter(Reservation.station_id == station_id)
    expired: list[Reservation] = []
    for r in q.all():
        if _hold_until(r) <= now:
            r.status = "expired"
            r.cancelled_at = now
            expired.append(r)
    if expired:
        db.flush()
    return expired


def _active_reserved_overlapping(
    db: Session,
    station_id: int,
    start: datetime,
    end: datetime,
    exclude_id: Optional[int] = None,
) -> list[Reservation]:
    """获取与 [start, end) 时间窗有重叠的、状态为 reserved 的预约。"""
    q = db.query(Reservation).filter(
        Reservation.station_id == station_id,
        Reservation.status == "reserved",
    )
    if exclude_id is not None:
        q = q.filter(Reservation.id != exclude_id)
    overlapping: list[Reservation] = []
    for r in q.all():
        r_start = r.planned_start
        r_end = _hold_until(r)
        if r_start < end and r_end > start:
            overlapping.append(r)
    return overlapping


def _peak_concurrency(reservations: list[Reservation], window_start: datetime, window_end: datetime) -> int:
    """计算给定预约列表在 [window_start, window_end) 内的并发峰值。"""
    events: list[tuple[datetime, int]] = []
    for r in reservations:
        s = max(r.planned_start, window_start)
        e = min(_hold_until(r), window_end)
        if s >= e:
            continue
        events.append((s, +1))
        events.append((e, -1))
    if not events:
        return 0
    # 同一时间点先减后加，避免相邻区间被错误叠加
    events.sort(key=lambda x: (x[0], x[1]))
    cur = peak = 0
    for _, delta in events:
        cur += delta
        if cur > peak:
            peak = cur
    return peak


def _earliest_available(
    db: Session,
    station: Station,
    start: datetime,
    duration_minutes: int,
) -> Optional[datetime]:
    """估算从 start 起最早能放下一个 duration_minutes 长度窗口的时刻。

    思路：扫描所有进行中预约的结束时刻（>= start），按时间从早到晚依次尝试把 start 推到该
    结束时刻；只要在该时刻往后 duration_minutes 内的并发不超过 battery_ready - 1（给新窗口让位），
    就返回该时刻。
    """
    if station.battery_ready <= 0:
        return None
    candidates = sorted(
        {
            max(start, _hold_until(r))
            for r in db.query(Reservation)
            .filter(Reservation.station_id == station.id, Reservation.status == "reserved")
            .all()
        }
    )
    candidates = [c for c in candidates if c >= start]
    for cand in candidates:
        end = cand + timedelta(minutes=duration_minutes)
        overlap = _active_reserved_overlapping(db, station.id, cand, end)
        if len(overlap) < station.battery_ready:
            return cand
    return None


def _promote_waitlist(db: Session, station_id: int) -> None:
    """容量空出后，按 FIFO 把候补预约转为正式预约。"""
    station = db.get(Station, station_id)
    if not station or station.status != "running":
        return
    waitlisted = (
        db.query(Reservation)
        .filter(Reservation.station_id == station_id, Reservation.status == "waitlisted")
        .order_by(Reservation.created_at.asc(), Reservation.id.asc())
        .all()
    )
    for r in waitlisted:
        end = _hold_until(r)
        overlap = _active_reserved_overlapping(db, station_id, r.planned_start, end)
        if len(overlap) < station.battery_ready:
            r.status = "reserved"
            db.flush()


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


# ---------- 接口 ----------
@router.get("", response_model=list[ReservationOut])
def list_reservations(
    station_id: Optional[int] = None,
    vehicle_id: Optional[int] = None,
    status: Optional[str] = Query(None, pattern="^(reserved|waitlisted|completed|cancelled|expired)$"),
    db: Session = Depends(get_db),
):
    _sweep_expirations(db, station_id)
    db.commit()
    q = db.query(Reservation)
    if station_id is not None:
        q = q.filter(Reservation.station_id == station_id)
    if vehicle_id is not None:
        q = q.filter(Reservation.vehicle_id == vehicle_id)
    if status is not None:
        q = q.filter(Reservation.status == status)
    rows = q.order_by(Reservation.id.desc()).all()
    return [_to_out(r) for r in rows]


@router.post("", response_model=ReservationOut, status_code=status.HTTP_201_CREATED)
def create_reservation(payload: ReservationCreate, db: Session = Depends(get_db)):
    vehicle = db.get(Vehicle, payload.vehicle_id)
    if not vehicle:
        raise HTTPException(status_code=404, detail="车辆不存在")
    station = db.get(Station, payload.station_id)
    if not station:
        raise HTTPException(status_code=404, detail="换电站不存在")
    if station.status != "running":
        raise HTTPException(status_code=422, detail="该换电站当前不可预约（非运营中）")
    if station.battery_ready <= 0:
        raise HTTPException(status_code=422, detail="该换电站暂无可分配电池")

    # 同一车辆已有进行中（含候补）的预约不允许重复下单
    dup = (
        db.query(Reservation)
        .filter(
            Reservation.vehicle_id == payload.vehicle_id,
            Reservation.status.in_(ACTIVE_STATUSES),
        )
        .first()
    )
    if dup:
        raise HTTPException(status_code=409, detail="该车辆已有进行中的预约")

    planned_start = payload.planned_start or datetime.utcnow()
    charging_minutes = int(station.charging_minutes or 0)
    duration = payload.service_minutes + charging_minutes
    end = planned_start + timedelta(minutes=duration)

    # 处理已过期占位
    _sweep_expirations(db, station.id)

    overlap = _active_reserved_overlapping(db, station.id, planned_start, end)
    if len(overlap) >= station.battery_ready:
        if payload.join_waitlist:
            r = Reservation(
                vehicle_id=payload.vehicle_id,
                station_id=payload.station_id,
                planned_start=planned_start,
                service_minutes=payload.service_minutes,
                charging_minutes=charging_minutes,
                planned_soc_after=payload.planned_soc_after,
                status="waitlisted",
            )
            db.add(r)
            db.commit()
            db.refresh(r)
            return _to_out(r)
        earliest = _earliest_available(db, station, planned_start, duration)
        raise HTTPException(
            status_code=409,
            detail={
                "detail": "可预约电池不足",
                "earliest_available": earliest.isoformat() if earliest else None,
            },
        )

    r = Reservation(
        vehicle_id=payload.vehicle_id,
        station_id=payload.station_id,
        planned_start=planned_start,
        service_minutes=payload.service_minutes,
        charging_minutes=charging_minutes,
        planned_soc_after=payload.planned_soc_after,
        status="reserved",
    )
    db.add(r)
    db.commit()
    db.refresh(r)
    return _to_out(r)


@router.get("/recommend", response_model=list[StationRecommendation])
def recommend(
    at: Optional[datetime] = None,
    latitude: Optional[float] = Query(None, ge=-90, le=90),
    longitude: Optional[float] = Query(None, ge=-180, le=180),
    service_minutes: int = Query(10, ge=1, le=24 * 60),
    db: Session = Depends(get_db),
):
    """推荐可预约站点：运营中且在指定时刻有可用电池。"""
    _sweep_expirations(db)
    db.commit()
    moment = at or datetime.utcnow()

    items: list[StationRecommendation] = []
    stations = db.query(Station).filter(Station.status == "running").all()
    for s in stations:
        if s.battery_ready <= 0:
            continue
        end = moment + timedelta(minutes=service_minutes + int(s.charging_minutes or 0))
        overlap = _active_reserved_overlapping(db, s.id, moment, end)
        available = max(0, s.battery_ready - len(overlap))
        if available <= 0:
            continue
        distance_km: Optional[float] = None
        if latitude is not None and longitude is not None and s.latitude is not None and s.longitude is not None:
            distance_km = _haversine_km(latitude, longitude, s.latitude, s.longitude)
        score = float(available) - (0.05 * distance_km if distance_km is not None else 0.0)
        items.append(
            StationRecommendation(
                station_id=s.id,
                station_name=s.name,
                available=available,
                distance_km=distance_km,
                score=score,
                latitude=s.latitude,
                longitude=s.longitude,
            )
        )
    # 主序：可约数降序；若提供了距离信息则改用 score
    if latitude is not None and longitude is not None:
        items.sort(key=lambda x: (-x.score, -x.available))
    else:
        items.sort(key=lambda x: -x.available)
    return items


@router.get("/stations/{station_id}/capacity", response_model=StationCapacityOut)
def station_capacity(station_id: int, at: Optional[datetime] = None, db: Session = Depends(get_db)):
    station = db.get(Station, station_id)
    if not station:
        raise HTTPException(status_code=404, detail="换电站不存在")
    _sweep_expirations(db, station_id)
    db.commit()
    moment = at or datetime.utcnow()
    end = moment + timedelta(seconds=1)
    overlap = _active_reserved_overlapping(db, station_id, moment, end)
    holds = len(overlap)
    return StationCapacityOut(
        station_id=station_id,
        at=moment,
        battery_ready=station.battery_ready,
        holds=holds,
        available=max(0, station.battery_ready - holds),
    )


@router.get("/stations/{station_id}/timeline", response_model=StationTimelineOut)
def station_timeline(
    station_id: int,
    start: datetime,
    end: datetime,
    db: Session = Depends(get_db),
):
    if end <= start:
        raise HTTPException(status_code=422, detail="end 必须晚于 start")
    station = db.get(Station, station_id)
    if not station:
        raise HTTPException(status_code=404, detail="换电站不存在")
    _sweep_expirations(db, station_id)
    db.commit()
    rs = (
        db.query(Reservation)
        .filter(Reservation.station_id == station_id, Reservation.status == "reserved")
        .all()
    )
    # 提取所有切分点
    points: set[datetime] = {start, end}
    for r in rs:
        rs_start = max(r.planned_start, start)
        rs_end = min(_hold_until(r), end)
        if rs_start < rs_end:
            points.add(rs_start)
            points.add(rs_end)
    sorted_points = sorted(points)
    segments: list[TimelineSegment] = []
    for a, b in zip(sorted_points, sorted_points[1:]):
        if a >= b:
            continue
        # 在区间中点判定并发数
        mid = a + (b - a) / 2
        cur = 0
        for r in rs:
            if r.planned_start <= mid < _hold_until(r):
                cur += 1
        segments.append(TimelineSegment(start=a, end=b, concurrency=cur))
    peak = _peak_concurrency(rs, start, end)
    return StationTimelineOut(
        station_id=station_id,
        start=start,
        end=end,
        battery_ready=station.battery_ready,
        peak_concurrency=peak,
        segments=segments,
    )


@router.get("/{reservation_id}", response_model=ReservationOut)
def get_reservation(reservation_id: int, db: Session = Depends(get_db)):
    r = db.get(Reservation, reservation_id)
    if not r:
        raise HTTPException(status_code=404, detail="预约不存在")
    return _to_out(r)


@router.post("/{reservation_id}/cancel", response_model=ReservationOut)
def cancel_reservation(reservation_id: int, db: Session = Depends(get_db)):
    r = db.get(Reservation, reservation_id)
    if not r:
        raise HTTPException(status_code=404, detail="预约不存在")
    if r.status in TERMINAL_STATUSES:
        raise HTTPException(status_code=409, detail="预约已处于终态，不可取消")
    r.status = "cancelled"
    r.cancelled_at = datetime.utcnow()
    db.flush()
    _promote_waitlist(db, r.station_id)
    db.commit()
    db.refresh(r)
    return _to_out(r)


@router.post("/{reservation_id}/complete", response_model=ReservationOut)
def complete_reservation(
    reservation_id: int,
    payload: ReservationComplete,
    db: Session = Depends(get_db),
):
    r = db.get(Reservation, reservation_id)
    if not r:
        raise HTTPException(status_code=404, detail="预约不存在")
    if r.status in TERMINAL_STATUSES:
        raise HTTPException(status_code=409, detail="预约已处于终态，不可核销")
    if r.status == "waitlisted":
        raise HTTPException(status_code=409, detail="候补中的预约不能直接核销")

    soc_after = r.planned_soc_after
    if payload.soc_before >= soc_after:
        raise HTTPException(status_code=422, detail="换电后电量应高于换电前电量")

    station = db.get(Station, r.station_id)
    vehicle = db.get(Vehicle, r.vehicle_id)
    if not station or not vehicle:
        raise HTTPException(status_code=404, detail="关联的车辆或站点不存在")
    if station.battery_ready <= 0:
        raise HTTPException(status_code=422, detail="该换电站暂无满电电池可换")

    record = SwapRecord(
        vehicle_id=r.vehicle_id,
        station_id=r.station_id,
        soc_before=payload.soc_before,
        soc_after=soc_after,
    )
    db.add(record)
    db.flush()  # 拿到 record.id

    vehicle.current_soc = soc_after
    station.battery_ready -= 1

    r.status = "completed"
    r.completed_at = datetime.utcnow()
    r.swap_record_id = record.id
    db.flush()

    _promote_waitlist(db, r.station_id)
    db.commit()
    db.refresh(r)
    return _to_out(r)


@router.post("/{reservation_id}/reschedule", response_model=ReservationOut)
def reschedule_reservation(
    reservation_id: int,
    payload: ReservationReschedule,
    db: Session = Depends(get_db),
):
    r = db.get(Reservation, reservation_id)
    if not r:
        raise HTTPException(status_code=404, detail="预约不存在")
    if r.status in TERMINAL_STATUSES:
        raise HTTPException(status_code=409, detail="预约已处于终态，不可改期")

    new_station_id = payload.station_id or r.station_id
    new_station = db.get(Station, new_station_id)
    if not new_station:
        raise HTTPException(status_code=404, detail="换电站不存在")
    if new_station.status != "running":
        raise HTTPException(status_code=422, detail="目标换电站当前不可预约")

    new_start = payload.planned_start or r.planned_start
    new_service = payload.service_minutes or r.service_minutes
    new_charging = int(new_station.charging_minutes or 0) if payload.station_id else r.charging_minutes
    duration = new_service + new_charging
    new_end = new_start + timedelta(minutes=duration)

    _sweep_expirations(db, new_station_id)

    overlap = _active_reserved_overlapping(db, new_station_id, new_start, new_end, exclude_id=r.id)
    if len(overlap) >= new_station.battery_ready:
        earliest = _earliest_available(db, new_station, new_start, duration)
        raise HTTPException(
            status_code=409,
            detail={
                "detail": "目标时间窗容量不足",
                "earliest_available": earliest.isoformat() if earliest else None,
            },
        )

    old_station_id = r.station_id
    r.station_id = new_station_id
    r.planned_start = new_start
    r.service_minutes = new_service
    r.charging_minutes = new_charging
    if r.status == "waitlisted":
        r.status = "reserved"
    db.flush()

    if old_station_id != new_station_id:
        _promote_waitlist(db, old_station_id)
    _promote_waitlist(db, new_station_id)
    db.commit()
    db.refresh(r)
    return _to_out(r)
