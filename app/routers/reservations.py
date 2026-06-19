"""换电预约调度路由（需登录）。

核心模型：
- 一次预约占用一块电池的时间窗：[planned_start_time, planned_start_time + service_duration + charge_duration)
- 同一站点任意时刻的并发预约数 ≤ battery_ready
- 终态（completed/cancelled/expired）不可再变更
- 候补队列不占容量，容量释放时按先来先到自动转正
"""
import math
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..database import get_db
from ..models import (
    RESERVATION_TERMINAL_STATUSES,
    Reservation,
    Station,
    SwapRecord,
    Vehicle,
    WaitlistEntry,
)
from ..schemas import (
    CapacityInfo,
    EarliestAvailable,
    RecommendStation,
    ReservationComplete,
    ReservationCreate,
    ReservationOut,
    ReservationReschedule,
    TimelineEvent,
    TimelineResponse,
    WaitlistOut,
)

router = APIRouter(
    prefix="/api/reservations",
    tags=["换电预约"],
    dependencies=[Depends(get_current_user)],
)

DEFAULT_SERVICE_DURATION = 30
EXPIRE_GRACE_MINUTES = 30


def _occupancy_end(
    start: datetime, service_duration: int, charge_duration: int
) -> datetime:
    return start + timedelta(minutes=service_duration + charge_duration)


def _intervals_overlap(s1: datetime, e1: datetime, s2: datetime, e2: datetime) -> bool:
    return s1 < e2 and s2 < e1


def _expire_overdue(db: Session, station_id: Optional[int] = None) -> None:
    """把已过期且未履约的预约标记为 expired。"""
    now = datetime.utcnow()
    q = db.query(Reservation).filter(
        Reservation.status == "reserved",
        Reservation.expires_at.isnot(None),
        Reservation.expires_at < now,
    )
    if station_id is not None:
        q = q.filter(Reservation.station_id == station_id)
    expired_list = q.all()
    for r in expired_list:
        r.status = "expired"


def _get_active_reservations(
    db: Session, station_id: int, start: datetime, end: datetime
) -> list[Reservation]:
    """获取指定站点在 [start, end) 区间内所有 reserved 状态且时间重叠的预约。"""
    _expire_overdue(db, station_id)
    all_reserved = (
        db.query(Reservation)
        .filter(
            Reservation.station_id == station_id,
            Reservation.status == "reserved",
        )
        .all()
    )
    result = []
    for r in all_reserved:
        r_start = r.planned_start_time
        r_end = _occupancy_end(r_start, r.service_duration, r.station.charge_duration)
        if _intervals_overlap(start, end, r_start, r_end):
            result.append(r)
    return result


def _max_concurrency_in_window(
    active: list[Reservation],
    win_start: datetime,
    win_end: datetime,
    charge_duration: int,
) -> int:
    """计算在 [win_start, win_end) 窗口内的最大并发预约数（扫描线算法）。"""
    events = []
    for r in active:
        s = r.planned_start_time
        e = _occupancy_end(s, r.service_duration, charge_duration)
        eff_s = max(s, win_start)
        eff_e = min(e, win_end)
        if eff_s < eff_e:
            events.append((eff_s, 1))
            events.append((eff_e, -1))
    events.sort(key=lambda x: (x[0], x[1]))
    cur = 0
    peak = 0
    for _, delta in events:
        cur += delta
        if cur > peak:
            peak = cur
    return peak


def _check_capacity(
    db: Session,
    station: Station,
    new_start: datetime,
    new_service_duration: int,
    exclude_reservation_id: Optional[int] = None,
) -> bool:
    """检查新预约/改期后是否超出容量。"""
    new_end = _occupancy_end(new_start, new_service_duration, station.charge_duration)
    query = db.query(Reservation).filter(
        Reservation.station_id == station.id,
        Reservation.status == "reserved",
    )
    if exclude_reservation_id is not None:
        query = query.filter(Reservation.id != exclude_reservation_id)
    candidates = query.all()
    events = []
    for r in candidates:
        s = r.planned_start_time
        e = _occupancy_end(s, r.service_duration, station.charge_duration)
        if _intervals_overlap(new_start, new_end, s, e):
            eff_s = max(s, new_start)
            eff_e = min(e, new_end)
            events.append((eff_s, 1))
            events.append((eff_e, -1))
    events.append((new_start, 1))
    events.append((new_end, -1))
    events.sort(key=lambda x: (x[0], x[1]))
    cur = 0
    for _, delta in events:
        cur += delta
        if cur > station.battery_ready:
            return False
    return True


def _find_earliest_available(
    db: Session,
    station: Station,
    desired_start: datetime,
    service_duration: int,
) -> datetime:
    """找到从 desired_start 起最早可预约的时间点。"""
    charge = station.charge_duration
    new_dur = service_duration + charge
    candidates = (
        db.query(Reservation)
        .filter(
            Reservation.station_id == station.id,
            Reservation.status == "reserved",
        )
        .all()
    )
    intervals = []
    for r in candidates:
        s = r.planned_start_time
        e = _occupancy_end(s, r.service_duration, charge)
        intervals.append((s, e))
    intervals.sort()

    candidate_times = [desired_start]
    for s, e in intervals:
        if e >= desired_start:
            candidate_times.append(e)

    def can_start_at(t: datetime) -> bool:
        new_s = t
        new_e = t + timedelta(minutes=new_dur)
        evts = []
        for s, e in intervals:
            if _intervals_overlap(new_s, new_e, s, e):
                es = max(s, new_s)
                ee = min(e, new_e)
                evts.append((es, 1))
                evts.append((ee, -1))
        evts.append((new_s, 1))
        evts.append((new_e, -1))
        evts.sort(key=lambda x: (x[0], x[1]))
        cur = 0
        for _, d in evts:
            cur += d
            if cur > station.battery_ready:
                return False
        return True

    for t in sorted(set(candidate_times)):
        if can_start_at(t):
            return t
    return desired_start


def _promote_waitlist(db: Session, station_id: int) -> None:
    """容量释放后，按创建顺序尝试把候补条目转正。"""
    _expire_overdue(db, station_id)
    station = db.get(Station, station_id)
    if not station:
        return
    waiting = (
        db.query(WaitlistEntry)
        .filter(
            WaitlistEntry.station_id == station_id,
            WaitlistEntry.reservation_id.is_(None),
        )
        .order_by(WaitlistEntry.created_at.asc())
        .all()
    )
    for w in waiting:
        has_existing = (
            db.query(Reservation)
            .filter(
                Reservation.vehicle_id == w.vehicle_id,
                Reservation.status == "reserved",
            )
            .first()
        )
        if has_existing:
            continue
        if _check_capacity(db, station, w.planned_start_time, w.service_duration):
            res = Reservation(
                vehicle_id=w.vehicle_id,
                station_id=w.station_id,
                planned_start_time=w.planned_start_time,
                service_duration=w.service_duration,
                planned_soc_after=w.planned_soc_after,
                status="reserved",
                expires_at=w.planned_start_time + timedelta(minutes=EXPIRE_GRACE_MINUTES),
            )
            db.add(res)
            db.flush()
            w.reservation_id = res.id
            db.flush()
        else:
            break


def _to_out(r: Reservation) -> ReservationOut:
    charge = r.station.charge_duration if r.station else 60
    occ_end = _occupancy_end(r.planned_start_time, r.service_duration, charge)
    return ReservationOut(
        id=r.id,
        vehicle_id=r.vehicle_id,
        station_id=r.station_id,
        vehicle_plate=r.vehicle.plate if r.vehicle else None,
        station_name=r.station.name if r.station else None,
        planned_start_time=r.planned_start_time,
        service_duration=r.service_duration,
        planned_soc_after=r.planned_soc_after,
        occupancy_end=occ_end,
        status=r.status,
        swap_record_id=r.swap_record_id,
        created_at=r.created_at,
        completed_at=r.completed_at,
        cancelled_at=r.cancelled_at,
        expires_at=r.expires_at,
    )


def _waitlist_to_out(w: WaitlistEntry) -> WaitlistOut:
    return WaitlistOut(
        id=w.id,
        vehicle_id=w.vehicle_id,
        station_id=w.station_id,
        vehicle_plate=w.vehicle.plate if w.vehicle else None,
        station_name=w.station.name if w.station else None,
        planned_start_time=w.planned_start_time,
        service_duration=w.service_duration,
        planned_soc_after=w.planned_soc_after,
        created_at=w.created_at,
        reservation_id=w.reservation_id,
    )


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c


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
    items = q.order_by(Reservation.planned_start_time.desc(), Reservation.id.desc()).all()
    return [_to_out(r) for r in items]


@router.get("/waitlist", response_model=list[WaitlistOut])
def list_waitlist(
    station_id: Optional[int] = None,
    db: Session = Depends(get_db),
):
    q = db.query(WaitlistEntry).filter(WaitlistEntry.reservation_id.is_(None))
    if station_id is not None:
        q = q.filter(WaitlistEntry.station_id == station_id)
    items = q.order_by(WaitlistEntry.created_at.asc()).all()
    return [_waitlist_to_out(w) for w in items]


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
        raise HTTPException(status_code=422, detail="该换电站当前不运营")

    start_time = payload.planned_start_time or datetime.utcnow()
    service_duration = payload.service_duration

    existing = (
        db.query(Reservation)
        .filter(
            Reservation.vehicle_id == payload.vehicle_id,
            Reservation.status == "reserved",
        )
        .first()
    )
    if existing:
        raise HTTPException(status_code=409, detail="该车辆已有进行中的预约")

    has_capacity = _check_capacity(db, station, start_time, service_duration)
    if not has_capacity:
        if payload.waitlist_on_conflict:
            wl = WaitlistEntry(
                vehicle_id=payload.vehicle_id,
                station_id=payload.station_id,
                planned_start_time=start_time,
                service_duration=service_duration,
                planned_soc_after=payload.planned_soc_after,
            )
            db.add(wl)
            db.commit()
            db.refresh(wl)
            raise HTTPException(
                status_code=202,
                detail={"message": "已加入候补队列", "waitlist_id": wl.id},
            )
        earliest = _find_earliest_available(db, station, start_time, service_duration)
        raise HTTPException(
            status_code=409,
            detail={
                "message": "该时段电池已约满",
                "earliest_available": earliest.isoformat(),
                "station_id": station.id,
            },
        )

    res = Reservation(
        vehicle_id=payload.vehicle_id,
        station_id=payload.station_id,
        planned_start_time=start_time,
        service_duration=service_duration,
        planned_soc_after=payload.planned_soc_after,
        status="reserved",
        expires_at=start_time + timedelta(minutes=EXPIRE_GRACE_MINUTES),
    )
    db.add(res)
    db.commit()
    db.refresh(res)
    return _to_out(res)


@router.get("/recommend", response_model=list[RecommendStation])
def recommend_stations(
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    at_time: Optional[datetime] = None,
    db: Session = Depends(get_db),
):
    _expire_overdue(db)
    now = at_time or datetime.utcnow()
    stations = db.query(Station).filter(Station.status == "running").all()
    results = []
    for st in stations:
        active = _get_active_reservations(
            db, st.id,
            now - timedelta(days=1),
            now + timedelta(days=1),
        )
        concurrent = 0
        for r in active:
            s = r.planned_start_time
            e = _occupancy_end(s, r.service_duration, st.charge_duration)
            if s <= now < e:
                concurrent += 1
        available = st.battery_ready - concurrent
        if available <= 0:
            continue
        distance = 0.0
        if lat is not None and lng is not None and (st.latitude != 0.0 or st.longitude != 0.0):
            distance = _haversine_km(lat, lng, st.latitude, st.longitude)
        score = available - distance * 0.05
        results.append(
            RecommendStation(
                station_id=st.id,
                station_name=st.name,
                address=st.address,
                longitude=st.longitude,
                latitude=st.latitude,
                available=available,
                distance_km=round(distance, 2),
                score=round(score, 3),
            )
        )
    results.sort(key=lambda x: (-x.score, x.distance_km))
    return results


@router.get("/capacity", response_model=CapacityInfo)
def get_capacity(
    station_id: int,
    at_time: Optional[datetime] = None,
    db: Session = Depends(get_db),
):
    _expire_overdue(db, station_id)
    station = db.get(Station, station_id)
    if not station:
        raise HTTPException(status_code=404, detail="换电站不存在")
    t = at_time or datetime.utcnow()
    active = _get_active_reservations(
        db, station_id,
        t - timedelta(days=1),
        t + timedelta(days=1),
    )
    concurrent = 0
    for r in active:
        s = r.planned_start_time
        e = _occupancy_end(s, r.service_duration, station.charge_duration)
        if s <= t < e:
            concurrent += 1
    return CapacityInfo(
        station_id=station_id,
        at_time=t,
        battery_ready=station.battery_ready,
        active_reservations=concurrent,
        available=station.battery_ready - concurrent,
    )


@router.get("/earliest", response_model=EarliestAvailable)
def earliest_available(
    station_id: int,
    desired_start: Optional[datetime] = None,
    service_duration: int = 30,
    db: Session = Depends(get_db),
):
    _expire_overdue(db, station_id)
    station = db.get(Station, station_id)
    if not station:
        raise HTTPException(status_code=404, detail="换电站不存在")
    start = desired_start or datetime.utcnow()
    if _check_capacity(db, station, start, service_duration):
        return EarliestAvailable(
            station_id=station_id,
            earliest_start=start,
            available=station.battery_ready,
        )
    earliest = _find_earliest_available(db, station, start, service_duration)
    return EarliestAvailable(
        station_id=station_id,
        earliest_start=earliest,
        available=station.battery_ready,
    )


@router.get("/timeline", response_model=TimelineResponse)
def get_timeline(
    station_id: int,
    start: datetime,
    end: datetime,
    db: Session = Depends(get_db),
):
    _expire_overdue(db, station_id)
    station = db.get(Station, station_id)
    if not station:
        raise HTTPException(status_code=404, detail="换电站不存在")
    active = _get_active_reservations(db, station_id, start, end)
    events = []
    scan_events = []
    for r in active:
        s = r.planned_start_time
        e = _occupancy_end(s, r.service_duration, station.charge_duration)
        es = max(s, start)
        ee = min(e, end)
        if es < ee:
            events.append(
                TimelineEvent(
                    start=s,
                    end=e,
                    reservation_id=r.id,
                    vehicle_id=r.vehicle_id,
                )
            )
            scan_events.append((es, 1))
            scan_events.append((ee, -1))
    scan_events.sort(key=lambda x: (x[0], x[1]))
    cur = 0
    peak = 0
    for _, d in scan_events:
        cur += d
        if cur > peak:
            peak = cur
    return TimelineResponse(
        station_id=station_id,
        start=start,
        end=end,
        events=events,
        peak_concurrency=peak,
        battery_ready=station.battery_ready,
    )


@router.get("/{reservation_id}", response_model=ReservationOut)
def get_reservation(reservation_id: int, db: Session = Depends(get_db)):
    r = db.get(Reservation, reservation_id)
    if not r:
        raise HTTPException(status_code=404, detail="预约不存在")
    return _to_out(r)


@router.post("/{reservation_id}/cancel", response_model=ReservationOut)
def cancel_reservation(reservation_id: int, db: Session = Depends(get_db)):
    _expire_overdue(db)
    r = db.get(Reservation, reservation_id)
    if not r:
        raise HTTPException(status_code=404, detail="预约不存在")
    if r.status in RESERVATION_TERMINAL_STATUSES:
        raise HTTPException(status_code=409, detail="该预约已处于终态，不可操作")
    r.status = "cancelled"
    r.cancelled_at = datetime.utcnow()
    db.commit()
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
    _expire_overdue(db)
    r = db.get(Reservation, reservation_id)
    if not r:
        raise HTTPException(status_code=404, detail="预约不存在")
    if r.status in RESERVATION_TERMINAL_STATUSES:
        raise HTTPException(status_code=409, detail="该预约已处于终态，不可改期")

    new_station_id = payload.station_id or r.station_id
    new_start = payload.planned_start_time or r.planned_start_time
    new_service = payload.service_duration or r.service_duration

    new_station = db.get(Station, new_station_id)
    if not new_station:
        raise HTTPException(status_code=404, detail="目标换电站不存在")
    if new_station.status != "running":
        raise HTTPException(status_code=422, detail="目标换电站当前不运营")

    old_station_id = r.station_id
    if not _check_capacity(db, new_station, new_start, new_service, exclude_reservation_id=r.id):
        earliest = _find_earliest_available(db, new_station, new_start, new_service)
        raise HTTPException(
            status_code=409,
            detail={
                "message": "改期后时段电池已约满",
                "earliest_available": earliest.isoformat(),
                "station_id": new_station.id,
            },
        )

    r.station_id = new_station_id
    r.planned_start_time = new_start
    r.service_duration = new_service
    r.expires_at = new_start + timedelta(minutes=EXPIRE_GRACE_MINUTES)
    db.commit()

    if old_station_id != new_station_id:
        _promote_waitlist(db, old_station_id)
    _promote_waitlist(db, new_station_id)
    db.commit()
    db.refresh(r)
    return _to_out(r)


@router.post("/{reservation_id}/complete", response_model=ReservationOut)
def complete_reservation(
    reservation_id: int,
    payload: ReservationComplete,
    db: Session = Depends(get_db),
):
    _expire_overdue(db)
    r = db.get(Reservation, reservation_id)
    if not r:
        raise HTTPException(status_code=404, detail="预约不存在")
    if r.status in RESERVATION_TERMINAL_STATUSES:
        raise HTTPException(status_code=409, detail="该预约已处于终态，不可操作")
    if payload.soc_before >= r.planned_soc_after:
        raise HTTPException(status_code=422, detail="换电后电量应高于换电前电量")

    vehicle = db.get(Vehicle, r.vehicle_id)
    station = r.station
    if not vehicle or not station:
        raise HTTPException(status_code=404, detail="车辆或换电站不存在")
    if station.battery_ready <= 0:
        raise HTTPException(status_code=409, detail="该换电站暂无满电电池可换")

    swap = SwapRecord(
        vehicle_id=r.vehicle_id,
        station_id=r.station_id,
        soc_before=payload.soc_before,
        soc_after=r.planned_soc_after,
        swapped_at=datetime.utcnow(),
    )
    db.add(swap)
    db.flush()

    vehicle.current_soc = r.planned_soc_after
    station.battery_ready -= 1
    r.status = "completed"
    r.swap_record_id = swap.id
    r.completed_at = datetime.utcnow()
    db.commit()
    _promote_waitlist(db, r.station_id)
    db.commit()
    db.refresh(r)
    return _to_out(r)
