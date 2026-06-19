"""换电预约调度路由（需登录）。"""
import math
from datetime import datetime, timedelta
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..database import get_db
from ..models import (
    Reservation,
    Station,
    SwapRecord,
    User,
    Vehicle,
    WaitlistEntry,
)
from ..schemas import (
    EarliestAvailability,
    ReservationComplete,
    ReservationCreate,
    ReservationOut,
    ReservationReschedule,
    StationAvailability,
    StationRecommendation,
    StationTimeline,
    TimelineInterval,
    WaitlistOut,
)

router = APIRouter(
    prefix="/api/reservations",
    tags=["换电预约"],
    dependencies=[Depends(get_current_user)],
)


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * R * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _to_out(res: Reservation) -> ReservationOut:
    return ReservationOut(
        id=res.id,
        vehicle_id=res.vehicle_id,
        station_id=res.station_id,
        status=res.status,
        planned_soc_after=res.planned_soc_after,
        planned_start_time=res.planned_start_time,
        service_duration=res.service_duration,
        occupied_until=res.occupied_until,
        swap_record_id=res.swap_record_id,
        completed_at=res.completed_at,
        cancelled_at=res.cancelled_at,
        expired_at=res.expired_at,
        created_at=res.created_at,
        updated_at=res.updated_at,
        notes=res.notes,
        vehicle_plate=res.vehicle.plate if res.vehicle else None,
        station_name=res.station.name if res.station else None,
    )


def _to_waitlist_out(entry: WaitlistEntry) -> WaitlistOut:
    return WaitlistOut(
        id=entry.id,
        vehicle_id=entry.vehicle_id,
        station_id=entry.station_id,
        planned_soc_after=entry.planned_soc_after,
        planned_start_time=entry.planned_start_time,
        service_duration=entry.service_duration,
        position=entry.position,
        promoted=entry.promoted,
        created_at=entry.created_at,
        vehicle_plate=entry.vehicle.plate if entry.vehicle else None,
        station_name=entry.station.name if entry.station else None,
    )


def _get_active_reservations_count(db: Session, station_id: int, at_time: Optional[datetime] = None) -> int:
    """计算某站点在指定时刻进行中（reserved）的预约数。"""
    query = db.query(Reservation).filter(
        Reservation.station_id == station_id,
        Reservation.status == "reserved",
    )
    return query.count()


def _count_overlapping_reservations(
    db: Session,
    station_id: int,
    start_time: datetime,
    end_time: datetime,
    exclude_id: Optional[int] = None,
) -> int:
    """计算与给定时间窗重叠的进行中预约数。"""
    query = db.query(Reservation).filter(
        Reservation.station_id == station_id,
        Reservation.status == "reserved",
        Reservation.planned_start_time.isnot(None),
        Reservation.occupied_until.isnot(None),
        Reservation.planned_start_time < end_time,
        Reservation.occupied_until > start_time,
    )
    if exclude_id is not None:
        query = query.filter(Reservation.id != exclude_id)
    return query.count()


def _promote_waitlist(db: Session, station_id: int) -> None:
    """容量释放时，按先来先到自动转正候补队列中能放得下的条目。"""
    station = db.get(Station, station_id)
    if not station:
        return

    waiting = (
        db.query(WaitlistEntry)
        .filter(
            WaitlistEntry.station_id == station_id,
            WaitlistEntry.promoted == False,
        )
        .order_by(WaitlistEntry.created_at.asc())
        .all()
    )

    for entry in waiting:
        active_count = _get_active_reservations_count(db, station_id)
        if entry.planned_start_time and entry.occupied_until:
            overlap = _count_overlapping_reservations(
                db, station_id, entry.planned_start_time, entry.occupied_until
            )
            can_fit = overlap < station.battery_ready
        else:
            can_fit = active_count < station.battery_ready

        if not can_fit:
            break

        res = Reservation(
            vehicle_id=entry.vehicle_id,
            station_id=entry.station_id,
            status="reserved",
            planned_soc_after=entry.planned_soc_after,
            planned_start_time=entry.planned_start_time,
            service_duration=entry.service_duration,
            occupied_until=entry.occupied_until,
        )
        db.add(res)
        db.flush()
        entry.promoted = True
        entry.promoted_reservation_id = res.id


def _expire_reservations(db: Session) -> None:
    """过期处理：planned_start_time + 过期宽限已过仍未履约的，标记为 expired。"""
    now = datetime.utcnow()
    grace = timedelta(minutes=30)
    expired = (
        db.query(Reservation)
        .filter(
            Reservation.status == "reserved",
            Reservation.planned_start_time.isnot(None),
            Reservation.planned_start_time + grace < now,
        )
        .all()
    )
    for res in expired:
        res.status = "expired"
        res.expired_at = now
    if expired:
        db.flush()
        station_ids = {r.station_id for r in expired}
        for sid in station_ids:
            _promote_waitlist(db, sid)


@router.get("", response_model=List[ReservationOut])
def list_reservations(
    station_id: Optional[int] = None,
    vehicle_id: Optional[int] = None,
    status: Optional[str] = None,
    db: Session = Depends(get_db),
):
    _expire_reservations(db)
    query = db.query(Reservation)
    if station_id is not None:
        query = query.filter(Reservation.station_id == station_id)
    if vehicle_id is not None:
        query = query.filter(Reservation.vehicle_id == vehicle_id)
    if status is not None:
        query = query.filter(Reservation.status == status)
    items = query.order_by(Reservation.created_at.desc()).all()
    return [_to_out(r) for r in items]


@router.get("/recommend", response_model=List[StationRecommendation])
def recommend_stations(
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
    at_time: Optional[datetime] = None,
    db: Session = Depends(get_db),
):
    _expire_reservations(db)
    stations = db.query(Station).filter(Station.status == "running").all()
    results = []
    for st in stations:
        if at_time:
            reserved_count = _count_overlapping_reservations(
                db, st.id, at_time, at_time + timedelta(minutes=1)
            )
        else:
            reserved_count = _get_active_reservations_count(db, st.id)
        available = st.battery_ready - reserved_count
        if available <= 0:
            continue
        dist_km = None
        score = float(available)
        if latitude is not None and longitude is not None and st.latitude is not None and st.longitude is not None:
            dist_km = _haversine_km(latitude, longitude, st.latitude, st.longitude)
            score = available - dist_km * 0.1
        results.append(
            StationRecommendation(
                station_id=st.id,
                station_name=st.name,
                address=st.address,
                available=available,
                longitude=st.longitude,
                latitude=st.latitude,
                distance_km=dist_km,
                score=score,
            )
        )
    results.sort(key=lambda x: x.score, reverse=True)
    return results


@router.get("/waitlist", response_model=List[WaitlistOut])
def list_waitlist(
    station_id: Optional[int] = None,
    db: Session = Depends(get_db),
):
    query = db.query(WaitlistEntry).filter(WaitlistEntry.promoted == False)
    if station_id is not None:
        query = query.filter(WaitlistEntry.station_id == station_id)
    items = query.order_by(WaitlistEntry.position.asc(), WaitlistEntry.created_at.asc()).all()
    positions = {}
    result = []
    for e in items:
        key = e.station_id
        positions[key] = positions.get(key, 0) + 1
        e.position = positions[key]
        result.append(_to_waitlist_out(e))
    db.commit()
    return result


@router.get("/availability/{station_id}", response_model=StationAvailability)
def get_station_availability(
    station_id: int,
    at_time: Optional[datetime] = None,
    db: Session = Depends(get_db),
):
    _expire_reservations(db)
    station = db.get(Station, station_id)
    if not station:
        raise HTTPException(status_code=404, detail="换电站不存在")
    if at_time:
        reserved_count = _count_overlapping_reservations(
            db, station_id, at_time, at_time + timedelta(minutes=1)
        )
    else:
        reserved_count = _get_active_reservations_count(db, station_id)
    available = station.battery_ready - reserved_count
    return StationAvailability(
        station_id=station.id,
        station_name=station.name,
        available=max(0, available),
        battery_ready=station.battery_ready,
        reserved_count=reserved_count,
    )


@router.get("/timeline/{station_id}", response_model=StationTimeline)
def get_station_timeline(
    station_id: int,
    start_time: datetime,
    end_time: datetime,
    db: Session = Depends(get_db),
):
    _expire_reservations(db)
    station = db.get(Station, station_id)
    if not station:
        raise HTTPException(status_code=404, detail="换电站不存在")

    events = []
    reservations = (
        db.query(Reservation)
        .filter(
            Reservation.station_id == station_id,
            Reservation.status == "reserved",
            Reservation.planned_start_time.isnot(None),
            Reservation.occupied_until.isnot(None),
            Reservation.planned_start_time < end_time,
            Reservation.occupied_until > start_time,
        )
        .all()
    )
    for r in reservations:
        s = max(r.planned_start_time, start_time)
        e = min(r.occupied_until, end_time)
        events.append((s, 1))
        events.append((e, -1))

    events.sort(key=lambda x: (x[0], x[1]))

    intervals: List[TimelineInterval] = []
    peak = 0
    current = 0
    prev_time = start_time
    for t, delta in events:
        if t > prev_time and current >= 0:
            intervals.append(TimelineInterval(start=prev_time, end=t, count=current))
        current += delta
        peak = max(peak, current)
        prev_time = t
    if prev_time < end_time:
        intervals.append(TimelineInterval(start=prev_time, end=end_time, count=current))

    peak = max(peak, current)
    return StationTimeline(
        station_id=station.id,
        station_name=station.name,
        start_time=start_time,
        end_time=end_time,
        intervals=intervals,
        peak_concurrent=peak,
        battery_ready=station.battery_ready,
    )


@router.get("/earliest/{station_id}", response_model=EarliestAvailability)
def get_earliest_availability(
    station_id: int,
    service_duration: int = Query(15, ge=1),
    db: Session = Depends(get_db),
):
    _expire_reservations(db)
    station = db.get(Station, station_id)
    if not station:
        raise HTTPException(status_code=404, detail="换电站不存在")

    now = datetime.utcnow()
    duration = timedelta(minutes=service_duration + station.battery_charge_duration)

    reservations = (
        db.query(Reservation)
        .filter(
            Reservation.station_id == station_id,
            Reservation.status == "reserved",
            Reservation.planned_start_time.isnot(None),
            Reservation.occupied_until.isnot(None),
            Reservation.occupied_until > now,
        )
        .order_by(Reservation.planned_start_time.asc())
        .all()
    )

    candidate = now
    while True:
        cand_end = candidate + duration
        overlap = 0
        for r in reservations:
            if r.planned_start_time < cand_end and r.occupied_until > candidate:
                overlap += 1
        if overlap < station.battery_ready:
            avail = station.battery_ready - overlap
            return EarliestAvailability(
                station_id=station.id,
                station_name=station.name,
                earliest_time=candidate,
                available_at_that_time=avail,
            )
        next_end = min(
            (r.occupied_until for r in reservations if r.occupied_until > candidate),
            default=candidate + timedelta(hours=1),
        )
        candidate = next_end


@router.get("/{reservation_id}", response_model=ReservationOut)
def get_reservation(reservation_id: int, db: Session = Depends(get_db)):
    _expire_reservations(db)
    res = db.get(Reservation, reservation_id)
    if not res:
        raise HTTPException(status_code=404, detail="预约不存在")
    return _to_out(res)


@router.post("", response_model=ReservationOut, status_code=status.HTTP_201_CREATED)
def create_reservation(payload: ReservationCreate, db: Session = Depends(get_db)):
    _expire_reservations(db)
    vehicle = db.get(Vehicle, payload.vehicle_id)
    if not vehicle:
        raise HTTPException(status_code=404, detail="车辆不存在")
    station = db.get(Station, payload.station_id)
    if not station:
        raise HTTPException(status_code=404, detail="换电站不存在")
    if station.status != "running":
        raise HTTPException(status_code=422, detail="该换电站当前不运营，无法预约")

    existing = (
        db.query(Reservation)
        .filter(
            Reservation.vehicle_id == payload.vehicle_id,
            Reservation.status == "reserved",
        )
        .first()
    )
    if existing:
        raise HTTPException(status_code=409, detail="该车辆已有进行中的预约，不可重复预约")

    occupied_until = None
    has_time = payload.planned_start_time is not None
    if has_time:
        total_minutes = payload.service_duration + station.battery_charge_duration
        occupied_until = payload.planned_start_time + timedelta(minutes=total_minutes)

    if has_time:
        overlap = _count_overlapping_reservations(
            db, station.id, payload.planned_start_time, occupied_until
        )
        can_fit = overlap < station.battery_ready
    else:
        active = _get_active_reservations_count(db, station.id)
        can_fit = active < station.battery_ready

    if not can_fit:
        if payload.join_waitlist:
            max_pos = (
                db.query(func.max(WaitlistEntry.position))
                .filter(WaitlistEntry.station_id == station.id)
                .scalar()
                or 0
            )
            entry = WaitlistEntry(
                vehicle_id=payload.vehicle_id,
                station_id=payload.station_id,
                planned_soc_after=payload.planned_soc_after,
                planned_start_time=payload.planned_start_time,
                service_duration=payload.service_duration,
                occupied_until=occupied_until,
                position=max_pos + 1,
            )
            db.add(entry)
            db.commit()
            db.refresh(entry)
            raise HTTPException(
                status_code=202,
                detail={"message": "已加入候补队列", "waitlist_id": entry.id},
            )
        earliest = None
        if has_time:
            duration = timedelta(minutes=payload.service_duration + station.battery_charge_duration)
            cand = datetime.utcnow()
            res_list = (
                db.query(Reservation)
                .filter(
                    Reservation.station_id == station.id,
                    Reservation.status == "reserved",
                    Reservation.planned_start_time.isnot(None),
                )
                .all()
            )
            for _ in range(100):
                cand_end = cand + duration
                o = sum(
                    1 for r in res_list
                    if r.planned_start_time < cand_end and r.occupied_until > cand
                )
                if o < station.battery_ready:
                    earliest = cand
                    break
                cand = min((r.occupied_until for r in res_list if r.occupied_until > cand), default=cand + timedelta(hours=1))
        raise HTTPException(
            status_code=409,
            detail={
                "message": "该换电站可预约电池不足",
                "earliest_available": earliest.isoformat() if earliest else None,
            },
        )

    res = Reservation(
        vehicle_id=payload.vehicle_id,
        station_id=payload.station_id,
        status="reserved",
        planned_soc_after=payload.planned_soc_after,
        planned_start_time=payload.planned_start_time,
        service_duration=payload.service_duration,
        occupied_until=occupied_until,
        notes=payload.notes,
    )
    db.add(res)
    db.commit()
    db.refresh(res)
    return _to_out(res)


@router.post("/{reservation_id}/cancel", response_model=ReservationOut)
def cancel_reservation(reservation_id: int, db: Session = Depends(get_db)):
    _expire_reservations(db)
    res = db.get(Reservation, reservation_id)
    if not res:
        raise HTTPException(status_code=404, detail="预约不存在")
    if res.status != "reserved":
        raise HTTPException(status_code=409, detail=f"预约状态为 {res.status}，无法取消")
    res.status = "cancelled"
    res.cancelled_at = datetime.utcnow()
    db.flush()
    _promote_waitlist(db, res.station_id)
    db.commit()
    db.refresh(res)
    return _to_out(res)


@router.post("/{reservation_id}/reschedule", response_model=ReservationOut)
def reschedule_reservation(
    reservation_id: int,
    payload: ReservationReschedule,
    db: Session = Depends(get_db),
):
    _expire_reservations(db)
    res = db.get(Reservation, reservation_id)
    if not res:
        raise HTTPException(status_code=404, detail="预约不存在")
    if res.status != "reserved":
        raise HTTPException(status_code=409, detail="终态预约不可改期")

    new_station_id = payload.station_id or res.station_id
    new_start = payload.planned_start_time if payload.planned_start_time is not None else res.planned_start_time
    new_service = payload.service_duration or res.service_duration

    new_station = db.get(Station, new_station_id)
    if not new_station:
        raise HTTPException(status_code=404, detail="目标换电站不存在")
    if new_station.status != "running":
        raise HTTPException(status_code=422, detail="目标换电站当前不运营")

    new_occupied_until = None
    if new_start is not None:
        total = new_service + new_station.battery_charge_duration
        new_occupied_until = new_start + timedelta(minutes=total)

    if new_start is not None:
        overlap = _count_overlapping_reservations(
            db, new_station_id, new_start, new_occupied_until, exclude_id=res.id
        )
        can_fit = overlap < new_station.battery_ready
    else:
        active = _get_active_reservations_count(db, new_station_id)
        if new_station_id != res.station_id:
            can_fit = active < new_station.battery_ready
        else:
            can_fit = (active - 1) < new_station.battery_ready

    if not can_fit:
        raise HTTPException(status_code=409, detail="改期后时间或站点容量不足")

    old_station_id = res.station_id
    res.station_id = new_station_id
    res.planned_start_time = new_start
    res.service_duration = new_service
    res.occupied_until = new_occupied_until
    db.flush()
    if old_station_id != new_station_id:
        _promote_waitlist(db, old_station_id)
    db.commit()
    db.refresh(res)
    return _to_out(res)


@router.post("/{reservation_id}/complete", response_model=ReservationOut)
def complete_reservation(
    reservation_id: int,
    payload: ReservationComplete,
    db: Session = Depends(get_db),
):
    _expire_reservations(db)
    res = db.get(Reservation, reservation_id)
    if not res:
        raise HTTPException(status_code=404, detail="预约不存在")
    if res.status != "reserved":
        raise HTTPException(status_code=409, detail=f"预约状态为 {res.status}，无法核销")
    if res.planned_soc_after <= payload.soc_before:
        raise HTTPException(status_code=422, detail="换电后电量应高于换电前电量")

    vehicle = db.get(Vehicle, res.vehicle_id)
    station = db.get(Station, res.station_id)
    if not vehicle or not station:
        raise HTTPException(status_code=404, detail="关联车辆或站点不存在")
    if station.battery_ready <= 0:
        raise HTTPException(status_code=422, detail="该换电站暂无满电电池可换")

    swap = SwapRecord(
        vehicle_id=res.vehicle_id,
        station_id=res.station_id,
        soc_before=payload.soc_before,
        soc_after=res.planned_soc_after,
    )
    db.add(swap)
    db.flush()

    vehicle.current_soc = res.planned_soc_after
    station.battery_ready -= 1
    res.status = "completed"
    res.swap_record_id = swap.id
    res.completed_at = datetime.utcnow()
    db.flush()
    _promote_waitlist(db, res.station_id)
    db.commit()
    db.refresh(res)
    return _to_out(res)
