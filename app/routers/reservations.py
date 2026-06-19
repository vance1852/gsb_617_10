"""换电预约路由（需登录）。"""
import math
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..database import get_db
from ..models import Reservation, Station, SwapRecord, User, Vehicle
from ..schemas import (
    CapacityInfo,
    EarliestSlot,
    ReservationComplete,
    ReservationCreate,
    ReservationOut,
    ReservationReschedule,
    StationAvailability,
    TimelineEntry,
    TimelineResponse,
)

router = APIRouter(
    prefix="/api/reservations",
    tags=["换电预约"],
    dependencies=[Depends(get_current_user)],
)

TERMINAL_STATUSES = {"completed", "cancelled", "expired"}
ACTIVE_STATUSES = {"reserved", "waitlist"}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _to_out(res: Reservation) -> ReservationOut:
    return ReservationOut(
        id=res.id,
        vehicle_id=res.vehicle_id,
        station_id=res.station_id,
        start_time=res.start_time,
        service_duration=res.service_duration,
        planned_soc_after=res.planned_soc_after,
        status=res.status,
        swap_record_id=res.swap_record_id,
        waitlist_position=res.waitlist_position,
        vehicle_plate=res.vehicle.plate if res.vehicle else None,
        station_name=res.station.name if res.station else None,
        created_at=res.created_at,
        completed_at=res.completed_at,
        cancelled_at=res.cancelled_at,
        expired_at=res.expired_at,
    )


def _end_time(res: Reservation, station: Optional[Station] = None) -> datetime:
    dur = res.service_duration
    if station:
        dur += station.charge_duration
    else:
        dur += 60
    return res.start_time + timedelta(minutes=dur)


def _count_active_reserved(db: Session, station_id: int) -> int:
    return (
        db.query(Reservation)
        .filter(Reservation.station_id == station_id, Reservation.status == "reserved")
        .count()
    )


def _promote_waitlist(db: Session, station_id: int) -> None:
    station = db.get(Station, station_id)
    if not station:
        return
    waitlist = (
        db.query(Reservation)
        .filter(Reservation.station_id == station_id, Reservation.status == "waitlist")
        .order_by(Reservation.waitlist_position.asc(), Reservation.created_at.asc())
        .all()
    )
    for w in waitlist:
        active_count = _count_active_reserved(db, station_id)
        if active_count >= station.battery_ready:
            break
        w.status = "reserved"
        w.waitlist_position = None


def _expire_overdue(db: Session) -> None:
    now = _utcnow()
    overdue = (
        db.query(Reservation)
        .filter(Reservation.status == "reserved", Reservation.start_time < now - timedelta(minutes=30))
        .all()
    )
    for r in overdue:
        r.status = "expired"
        r.expired_at = now
    station_ids = {r.station_id for r in overdue}
    for sid in station_ids:
        _promote_waitlist(db, sid)


@router.get("", response_model=list[ReservationOut])
def list_reservations(
    station_id: Optional[int] = None,
    vehicle_id: Optional[int] = None,
    status_filter: Optional[str] = Query(None, alias="status"),
    db: Session = Depends(get_db),
):
    _expire_overdue(db)
    q = db.query(Reservation)
    if station_id is not None:
        q = q.filter(Reservation.station_id == station_id)
    if vehicle_id is not None:
        q = q.filter(Reservation.vehicle_id == vehicle_id)
    if status_filter is not None:
        q = q.filter(Reservation.status == status_filter)
    items = q.order_by(Reservation.created_at.desc()).all()
    return [_to_out(r) for r in items]


@router.get("/recommend", response_model=list[StationAvailability])
def recommend_stations(
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    at: Optional[datetime] = None,
    db: Session = Depends(get_db),
):
    _expire_overdue(db)
    point_time = at or _utcnow()
    stations = db.query(Station).filter(Station.status == "running").all()
    results = []
    for st in stations:
        active = _count_active_for_time(db, st.id, point_time)
        available = st.battery_ready - active
        if available <= 0:
            continue
        entry = StationAvailability(
            station_id=st.id,
            station_name=st.name,
            available=available,
            latitude=st.latitude,
            longitude=st.longitude,
        )
        if lat is not None and lng is not None and st.latitude is not None and st.longitude is not None:
            dist = _haversine_km(lat, lng, st.latitude, st.longitude)
            entry.distance_km = round(dist, 3)
            entry.score = round(available - dist * 0.1, 3)
        else:
            entry.score = float(available)
        results.append(entry)
    results.sort(key=lambda x: (-x.score if x.score is not None else 0))
    return results


@router.get("/availability", response_model=CapacityInfo)
def get_availability(
    station_id: int,
    at: Optional[datetime] = None,
    db: Session = Depends(get_db),
):
    _expire_overdue(db)
    station = db.get(Station, station_id)
    if not station:
        raise HTTPException(status_code=404, detail="换电站不存在")
    point_time = at or _utcnow()
    active = _count_active_for_time(db, station_id, point_time)
    available = max(0, station.battery_ready - active)
    return CapacityInfo(available=available, total=station.battery_ready, peak_concurrent=active)


@router.get("/timeline", response_model=TimelineResponse)
def get_timeline(
    station_id: int,
    start: datetime,
    end: datetime,
    db: Session = Depends(get_db),
):
    _expire_overdue(db)
    station = db.get(Station, station_id)
    if not station:
        raise HTTPException(status_code=404, detail="换电站不存在")
    active_reservations = (
        db.query(Reservation)
        .filter(
            Reservation.station_id == station_id,
            Reservation.status == "reserved",
        )
        .all()
    )
    entries = []
    events = []
    for r in active_reservations:
        w_end = _end_time(r, station)
        if w_end <= start or r.start_time >= end:
            continue
        entries.append(
            TimelineEntry(
                start=max(r.start_time, start),
                end=min(w_end, end),
                reservation_id=r.id,
                vehicle_id=r.vehicle_id,
            )
        )
        events.append((max(r.start_time, start), 1))
        events.append((min(w_end, end), -1))
    events.sort(key=lambda x: (x[0], x[1]))
    peak = 0
    cur = 0
    for _, delta in events:
        cur += delta
        peak = max(peak, cur)
    return TimelineResponse(
        station_id=station_id,
        station_name=station.name,
        start=start,
        end=end,
        total_capacity=station.battery_ready,
        peak_concurrent=peak,
        entries=entries,
    )


@router.get("/earliest", response_model=EarliestSlot)
def earliest_available(
    station_id: int,
    service_duration: int = Query(10, ge=1),
    after: Optional[datetime] = None,
    db: Session = Depends(get_db),
):
    _expire_overdue(db)
    station = db.get(Station, station_id)
    if not station:
        raise HTTPException(status_code=404, detail="换电站不存在")
    if station.status != "running":
        raise HTTPException(status_code=422, detail="换电站不在运营状态")
    window = timedelta(minutes=service_duration + station.charge_duration)
    start = after or _utcnow()
    reserved = (
        db.query(Reservation)
        .filter(Reservation.station_id == station_id, Reservation.status == "reserved")
        .all()
    )
    intervals = []
    for r in reserved:
        intervals.append((r.start_time, _end_time(r, station)))
    intervals.sort()
    candidate = start
    while True:
        cand_end = candidate + window
        overlaps = 0
        for s, e in intervals:
            if s < cand_end and e > candidate:
                overlaps += 1
        if overlaps < station.battery_ready:
            return EarliestSlot(
                station_id=station_id,
                station_name=station.name,
                earliest_start=candidate,
            )
        next_start = candidate + timedelta(minutes=1)
        for s, e in intervals:
            if s > candidate:
                next_start = min(next_start, s)
        candidate = next_start


@router.get("/{reservation_id}", response_model=ReservationOut)
def get_reservation(reservation_id: int, db: Session = Depends(get_db)):
    _expire_overdue(db)
    res = db.get(Reservation, reservation_id)
    if not res:
        raise HTTPException(status_code=404, detail="预约不存在")
    return _to_out(res)


@router.post("", response_model=ReservationOut, status_code=status.HTTP_201_CREATED)
def create_reservation(payload: ReservationCreate, db: Session = Depends(get_db)):
    _expire_overdue(db)
    vehicle = db.get(Vehicle, payload.vehicle_id)
    if not vehicle:
        raise HTTPException(status_code=404, detail="车辆不存在")
    station = db.get(Station, payload.station_id)
    if not station:
        raise HTTPException(status_code=404, detail="换电站不存在")
    if station.status != "running":
        raise HTTPException(status_code=422, detail="换电站不在运营状态")

    existing_active = (
        db.query(Reservation)
        .filter(
            Reservation.vehicle_id == payload.vehicle_id,
            Reservation.status.in_(["reserved", "waitlist"]),
        )
        .first()
    )
    if existing_active:
        raise HTTPException(status_code=409, detail="该车辆已有进行中的预约")

    start_time = payload.start_time or _utcnow()
    active_count = _count_active_for_time(db, station.id, start_time)

    if active_count >= station.battery_ready:
        if not payload.waitlist_if_full:
            raise HTTPException(status_code=409, detail="该时段换电站电池已约满")
        wl_count = (
            db.query(Reservation)
            .filter(Reservation.station_id == station.id, Reservation.status == "waitlist")
            .count()
        )
        res = Reservation(
            vehicle_id=payload.vehicle_id,
            station_id=payload.station_id,
            start_time=start_time,
            service_duration=payload.service_duration,
            planned_soc_after=payload.planned_soc_after,
            status="waitlist",
            waitlist_position=wl_count + 1,
        )
        db.add(res)
        db.commit()
        db.refresh(res)
        return _to_out(res)

    res = Reservation(
        vehicle_id=payload.vehicle_id,
        station_id=payload.station_id,
        start_time=start_time,
        service_duration=payload.service_duration,
        planned_soc_after=payload.planned_soc_after,
        status="reserved",
    )
    db.add(res)
    db.commit()
    db.refresh(res)
    return _to_out(res)


@router.post("/{reservation_id}/cancel", response_model=ReservationOut)
def cancel_reservation(reservation_id: int, db: Session = Depends(get_db)):
    _expire_overdue(db)
    res = db.get(Reservation, reservation_id)
    if not res:
        raise HTTPException(status_code=404, detail="预约不存在")
    if res.status in TERMINAL_STATUSES:
        raise HTTPException(status_code=409, detail="该预约已为终态，无法取消")
    if res.status == "reserved":
        res.status = "cancelled"
        res.cancelled_at = _utcnow()
        db.commit()
        _promote_waitlist(db, res.station_id)
        db.refresh(res)
    elif res.status == "waitlist":
        res.status = "cancelled"
        res.cancelled_at = _utcnow()
        res.waitlist_position = None
        db.commit()
        db.refresh(res)
    return _to_out(res)


@router.post("/{reservation_id}/reschedule", response_model=ReservationOut)
def reschedule_reservation(
    reservation_id: int,
    payload: ReservationReschedule,
    db: Session = Depends(get_db),
):
    _expire_overdue(db)
    res = db.get(Reservation, reservation_id)
    if not res:
        raise HTTPException(status_code=404, detail="预约不存在")
    if res.status in TERMINAL_STATUSES:
        raise HTTPException(status_code=409, detail="终态预约不可改期")

    new_station_id = payload.station_id or res.station_id
    new_start = payload.start_time or res.start_time
    new_dur = payload.service_duration or res.service_duration

    new_station = db.get(Station, new_station_id)
    if not new_station:
        raise HTTPException(status_code=404, detail="目标换电站不存在")
    if new_station.status != "running":
        raise HTTPException(status_code=422, detail="目标换电站不在运营状态")

    old_station_id = res.station_id
    was_reserved = res.status == "reserved"

    if was_reserved:
        res.status = "cancelled"
        res.cancelled_at = _utcnow()
        db.flush()

    active_count = _count_active_for_time(db, new_station_id, new_start, exclude_id=res.id)
    if active_count >= new_station.battery_ready:
        db.rollback()
        raise HTTPException(status_code=409, detail="目标时段电池已约满，改期失败")

    res.station_id = new_station_id
    res.start_time = new_start
    res.service_duration = new_dur
    res.status = "reserved"
    res.cancelled_at = None
    res.waitlist_position = None
    db.commit()

    if old_station_id != new_station_id or was_reserved:
        _promote_waitlist(db, old_station_id)
    if old_station_id != new_station_id:
        _promote_waitlist(db, new_station_id)
    db.refresh(res)
    return _to_out(res)


@router.post("/{reservation_id}/complete", response_model=ReservationOut)
def complete_reservation(
    reservation_id: int,
    payload: ReservationComplete,
    db: Session = Depends(get_db),
):
    _expire_overdue(db)
    res = db.get(Reservation, reservation_id)
    if not res:
        raise HTTPException(status_code=404, detail="预约不存在")
    if res.status in TERMINAL_STATUSES:
        raise HTTPException(status_code=409, detail="该预约已为终态，无法核销")

    soc_after = payload.soc_after if payload.soc_after is not None else res.planned_soc_after
    if soc_after <= payload.soc_before:
        raise HTTPException(status_code=422, detail="换电后电量应高于换电前电量")

    vehicle = db.get(Vehicle, res.vehicle_id)
    station = db.get(Station, res.station_id)
    if not vehicle or not station:
        raise HTTPException(status_code=404, detail="车辆或换电站不存在")

    if station.battery_ready <= 0:
        raise HTTPException(status_code=422, detail="该换电站暂无满电电池可换")

    swapped_at = payload.swapped_at or _utcnow()
    swap = SwapRecord(
        vehicle_id=res.vehicle_id,
        station_id=res.station_id,
        soc_before=payload.soc_before,
        soc_after=soc_after,
        swapped_at=swapped_at,
    )
    db.add(swap)
    db.flush()

    vehicle.current_soc = soc_after
    station.battery_ready -= 1

    res.status = "completed"
    res.swap_record_id = swap.id
    res.completed_at = swapped_at
    res.waitlist_position = None
    db.commit()
    _promote_waitlist(db, res.station_id)
    db.refresh(res)
    return _to_out(res)


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _count_active_for_time(
    db: Session,
    station_id: int,
    t: datetime,
    exclude_id: Optional[int] = None,
) -> int:
    import logging
    logger = logging.getLogger(__name__)
    reserved = (
        db.query(Reservation)
        .filter(Reservation.station_id == station_id, Reservation.status == "reserved")
        .all()
    )
    count = 0
    for r in reserved:
        if exclude_id is not None and r.id == exclude_id:
            continue
        station = r.station
        window_end = r.start_time + timedelta(minutes=r.service_duration + station.charge_duration)
        if r.start_time <= t < window_end:
            count += 1
    return count
