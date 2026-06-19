"""换电预约与智能调度系统 —— 功能验收测试。

本文件描述「换电预约调度」新功能应有的行为，是该功能的验收契约。
功能实现前这些用例会失败；实现完成后，连同既有 tests/test_api.py 应全部通过。

核心模型（实现必须严格遵循，否则无法通过）：
- 换电站新增字段：latitude、longitude（经纬度）、recharge_minutes（一块电池换下后需要充电多久才再次可用，>=0）。
- 预约是「时间窗」的：请求带 start_at（ISO 时间字符串）与 service_minutes（换电服务时长，>0）。
  一条预约会占用该站的一块电池，占用的时间窗为半开区间
      occupied = [start_at, start_at + service_minutes + recharge_minutes)
  即「服务时长 + 充电时长」之内这块电池不可被别的预约占用。
- 容量约束（关键）：对某站，任意时刻处于占用状态的「进行中（reserved）预约」数量
  不得超过该站的 battery_ready（满电电池数）。等价地，新预约可被接受当且仅当：
  把它与该站所有进行中预约一起做区间重叠扫描后，任一时刻的并发占用数 <= battery_ready。
  半开区间语义：[a,b) 与 [c,d) 重叠 当且仅当 a < d 且 c < b（首尾相接不算重叠）。
- 同一辆车不能持有两条「时间窗相互重叠」的进行中预约。
- 状态机：reserved → completed / cancelled / expired；终态不可再被核销或取消。
- 核销（complete）联动换电：生成一条换电记录、更新车辆 SOC、标记 completed（不改 battery_ready，
  库存由时间窗容量模型负责，而非递减计数）。
- 过期（expire）：把占用窗口结束时间 <= as_of 且仍为 reserved 的预约置为 expired，释放其容量。
- 推荐（recommend）：给定查询点经纬度 lat/lng 与时刻 at，返回「运营中且在 at 时刻可用电池数>0」
  的站点，按评分降序；评分定义为 score = available - 0.1 * distance_km（distance_km 为查询点到
  站点的 haversine 距离，单位 km）。每项含 station_id、station_name、distance_km、available、score。

约定接口（均需登录鉴权）：
- POST /api/reservations                         创建预约
- GET  /api/reservations                         列表，支持 ?station_id= &vehicle_id= &status=
- GET  /api/reservations/{id}                    详情
- POST /api/reservations/{id}/cancel             取消
- POST /api/reservations/{id}/complete           核销（联动换电）
- POST /api/reservations/expire                  批量过期，body {as_of, station_id?}
- GET  /api/reservations/availability            ?station_id= &at=   返回 {available}
- GET  /api/reservations/recommend               ?lat= &lng= &at=    返回评分推荐站点列表
- POST /api/reservations/{id}/reschedule         改期，body {start_at, service_minutes?, station_id?}
- GET  /api/reservations/timeline                ?station_id= &from= &to=  返回 {intervals, peak}

补充行为（实现必须遵循）：
- 候补：POST /api/reservations 创建时 body 可带 waitlist=true。当因容量不足本应拒绝时，若 waitlist=true
  则创建为 status="waitlisted"（候补，不占用容量），返回 201；若未带 waitlist 则返回 409。
- 自动递补：当某站容量被释放（取消 / 过期 / 改期离开该窗口）后，应按创建时间 FIFO，将该站
  「其时间窗此刻能放得下」的 waitlisted 预约自动转为 reserved（占用容量后继续尝试下一条）。
- 最早可约建议：因容量不足返回 409 时，响应体须为顶层 JSON {"detail": ..., "next_available_at": <ISO 或 null>}，
  next_available_at 为不早于请求 start_at、且相同时长窗口能被容纳的最早开始时刻（无则为 null）。
  注意需用 JSONResponse 返回顶层字段，而非默认 HTTPException 的嵌套 detail。
- 改期（reschedule）：仅 reserved 可改期（否则 409）；改期需对新时间窗/新站点重新做运营状态、容量
  （排除自身占用后核算）与同车重叠校验；改期成功后释放原窗口容量并可能触发自动递补。
- 时间线（timeline）：返回某站在 [from, to) 内所有 reserved 预约的占用区间
  intervals=[{reservation_id, vehicle_id, start_at, end_at}]（按 start 升序），以及该区间内的并发占用峰值 peak。
"""
import uuid

from fastapi.testclient import TestClient

from app.main import app
from app.seed import init_db

init_db()
client = TestClient(app)


def _headers() -> dict:
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _t(hhmm: str) -> str:
    """构造确定性 ISO 时间戳（远期日期，避免与基于当前时间的逻辑相互干扰）。"""
    return f"2030-01-01T{hhmm}:00"


def _new_station(
    h: dict,
    battery_ready: int = 3,
    recharge_minutes: int = 0,
    status: str = "running",
    latitude: float = 0.0,
    longitude: float = 0.0,
    slot_total: int = 20,
) -> dict:
    r = client.post(
        "/api/stations",
        json={
            "name": f"调度测试站{uuid.uuid4().hex[:6]}",
            "address": "测试地址",
            "slot_total": slot_total,
            "battery_ready": battery_ready,
            "status": status,
            "latitude": latitude,
            "longitude": longitude,
            "recharge_minutes": recharge_minutes,
        },
        headers=h,
    )
    assert r.status_code == 201, r.text
    return r.json()


def _new_vehicle(h: dict, soc: float = 10.0) -> dict:
    r = client.post(
        "/api/vehicles",
        json={"plate": f"沪R{uuid.uuid4().hex[:5]}", "model": "调度测试车", "current_soc": soc},
        headers=h,
    )
    assert r.status_code == 201, r.text
    return r.json()


def _reserve(h, vehicle_id, station_id, start="08:00", service=60, soc_after=100.0):
    return client.post(
        "/api/reservations",
        json={
            "vehicle_id": vehicle_id,
            "station_id": station_id,
            "start_at": _t(start),
            "service_minutes": service,
            "planned_soc_after": soc_after,
        },
        headers=h,
    )


def test_reservations_requires_auth():
    assert client.get("/api/reservations").status_code == 401


def test_create_reservation_basic():
    h = _headers()
    st = _new_station(h, battery_ready=3)
    v = _new_vehicle(h)
    r = _reserve(h, v["id"], st["id"])
    assert r.status_code == 201, r.text
    data = r.json()
    assert data["status"] == "reserved"
    assert data["vehicle_id"] == v["id"] and data["station_id"] == st["id"]
    assert data["station_name"] == st["name"]
    assert data["swap_record_id"] is None
    assert data["completed_at"] is None


def test_reserve_missing_entities():
    h = _headers()
    st = _new_station(h)
    v = _new_vehicle(h)
    assert _reserve(h, 999999, st["id"]).status_code == 404
    assert _reserve(h, v["id"], 999999).status_code == 404


def test_cannot_reserve_non_running_station():
    h = _headers()
    st = _new_station(h, battery_ready=3, status="maintenance")
    v = _new_vehicle(h)
    assert _reserve(h, v["id"], st["id"]).status_code == 422


def test_invalid_service_minutes():
    h = _headers()
    st = _new_station(h, battery_ready=3)
    v = _new_vehicle(h)
    assert _reserve(h, v["id"], st["id"], service=0).status_code == 422


def test_capacity_overlap_rejected_single_battery():
    h = _headers()
    st = _new_station(h, battery_ready=1, recharge_minutes=0)
    v1, v2 = _new_vehicle(h), _new_vehicle(h)
    assert _reserve(h, v1["id"], st["id"], start="08:00", service=60).status_code == 201
    # [08:30,09:30) 与 [08:00,09:00) 重叠，仅 1 块电池 → 409
    assert _reserve(h, v2["id"], st["id"], start="08:30", service=60).status_code == 409


def test_capacity_adjacent_window_ok():
    h = _headers()
    st = _new_station(h, battery_ready=1, recharge_minutes=0)
    v1, v2 = _new_vehicle(h), _new_vehicle(h)
    assert _reserve(h, v1["id"], st["id"], start="08:00", service=60).status_code == 201
    # [09:00,10:00) 与 [08:00,09:00) 首尾相接，不算重叠 → 可接受
    assert _reserve(h, v2["id"], st["id"], start="09:00", service=60).status_code == 201


def test_capacity_two_batteries_third_overlap_rejected():
    h = _headers()
    st = _new_station(h, battery_ready=2, recharge_minutes=0)
    v1, v2, v3 = _new_vehicle(h), _new_vehicle(h), _new_vehicle(h)
    assert _reserve(h, v1["id"], st["id"], start="08:00", service=60).status_code == 201
    assert _reserve(h, v2["id"], st["id"], start="08:15", service=60).status_code == 201
    # 三者在 08:30 同时占用 → 并发 3 > 2 → 409
    assert _reserve(h, v3["id"], st["id"], start="08:30", service=60).status_code == 409


def test_recharge_extends_occupancy_window():
    h = _headers()
    st = _new_station(h, battery_ready=1, recharge_minutes=30)
    v1, v2, v3 = _new_vehicle(h), _new_vehicle(h), _new_vehicle(h)
    # v1 占用 [08:00, 08:30+30=09:00)
    assert _reserve(h, v1["id"], st["id"], start="08:00", service=30).status_code == 201
    # v2 [08:45,...) 落在 v1 充电窗口内 → 409
    assert _reserve(h, v2["id"], st["id"], start="08:45", service=30).status_code == 409
    # v3 [09:00,...) 恰好在 v1 占用窗口结束处 → 可接受
    assert _reserve(h, v3["id"], st["id"], start="09:00", service=30).status_code == 201


def test_cancel_releases_capacity():
    h = _headers()
    st = _new_station(h, battery_ready=1, recharge_minutes=0)
    v1, v2 = _new_vehicle(h), _new_vehicle(h)
    r1 = _reserve(h, v1["id"], st["id"], start="08:00", service=60)
    assert r1.status_code == 201
    rid = r1.json()["id"]
    assert _reserve(h, v2["id"], st["id"], start="08:30", service=60).status_code == 409
    c = client.post(f"/api/reservations/{rid}/cancel", headers=h)
    assert c.status_code == 200 and c.json()["status"] == "cancelled"
    assert _reserve(h, v2["id"], st["id"], start="08:30", service=60).status_code == 201


def test_vehicle_overlapping_double_book_rejected():
    h = _headers()
    st = _new_station(h, battery_ready=5, recharge_minutes=0)
    v = _new_vehicle(h)
    assert _reserve(h, v["id"], st["id"], start="08:00", service=60).status_code == 201
    # 同车重叠窗口 → 409
    assert _reserve(h, v["id"], st["id"], start="08:30", service=60).status_code == 409
    # 同车不重叠窗口 → 允许
    assert _reserve(h, v["id"], st["id"], start="09:00", service=60).status_code == 201


def test_availability_endpoint():
    h = _headers()
    st = _new_station(h, battery_ready=2, recharge_minutes=0)
    v1, v2 = _new_vehicle(h), _new_vehicle(h)
    assert _reserve(h, v1["id"], st["id"], start="08:00", service=60).status_code == 201
    assert _reserve(h, v2["id"], st["id"], start="08:15", service=60).status_code == 201
    # 08:30 两条都在占用 → 可用 0
    a0 = client.get(f"/api/reservations/availability?station_id={st['id']}&at={_t('08:30')}", headers=h)
    assert a0.status_code == 200 and a0.json()["available"] == 0
    # 12:00 无占用 → 可用 2
    a2 = client.get(f"/api/reservations/availability?station_id={st['id']}&at={_t('12:00')}", headers=h)
    assert a2.status_code == 200 and a2.json()["available"] == 2


def test_complete_creates_swap_and_updates_vehicle():
    h = _headers()
    st = _new_station(h, battery_ready=2, recharge_minutes=0)
    v = _new_vehicle(h, soc=10.0)
    rid = _reserve(h, v["id"], st["id"], start="08:00", service=60, soc_after=100.0).json()["id"]
    before = len(client.get("/api/swaps", headers=h).json())
    comp = client.post(f"/api/reservations/{rid}/complete", json={"soc_before": 10.0}, headers=h)
    assert comp.status_code == 200, comp.text
    body = comp.json()
    assert body["status"] == "completed"
    assert body["swap_record_id"] is not None
    assert body["completed_at"] is not None
    v_after = client.get(f"/api/vehicles/{v['id']}", headers=h).json()
    assert v_after["current_soc"] == 100.0
    after = len(client.get("/api/swaps", headers=h).json())
    assert after == before + 1


def test_complete_invalid_soc():
    h = _headers()
    st = _new_station(h, battery_ready=2, recharge_minutes=0)
    v = _new_vehicle(h, soc=10.0)
    rid = _reserve(h, v["id"], st["id"], start="08:00", service=60, soc_after=40.0).json()["id"]
    bad = client.post(f"/api/reservations/{rid}/complete", json={"soc_before": 60.0}, headers=h)
    assert bad.status_code == 422


def test_state_machine_terminal():
    h = _headers()
    st = _new_station(h, battery_ready=2, recharge_minutes=0)
    v = _new_vehicle(h, soc=10.0)
    rid = _reserve(h, v["id"], st["id"], start="08:00", service=60).json()["id"]
    assert client.post(f"/api/reservations/{rid}/complete", json={"soc_before": 10.0}, headers=h).status_code == 200
    assert client.post(f"/api/reservations/{rid}/complete", json={"soc_before": 10.0}, headers=h).status_code == 409
    assert client.post(f"/api/reservations/{rid}/cancel", headers=h).status_code == 409


def test_expire_frees_capacity():
    h = _headers()
    st = _new_station(h, battery_ready=1, recharge_minutes=0)
    v1, v2 = _new_vehicle(h), _new_vehicle(h)
    rid = _reserve(h, v1["id"], st["id"], start="08:00", service=60).json()["id"]
    # 占用窗口 [08:00,09:00)，as_of=09:00 时窗口已结束 → 应被置为 expired
    exp = client.post(
        "/api/reservations/expire",
        json={"as_of": _t("09:00"), "station_id": st["id"]},
        headers=h,
    )
    assert exp.status_code == 200
    assert client.get(f"/api/reservations/{rid}", headers=h).json()["status"] == "expired"
    # 容量释放后，原本重叠的预约现在可成功
    assert _reserve(h, v2["id"], st["id"], start="08:30", service=60).status_code == 201


def test_list_filter_and_detail():
    h = _headers()
    st = _new_station(h, battery_ready=3, recharge_minutes=0)
    v = _new_vehicle(h)
    rid = _reserve(h, v["id"], st["id"], start="08:00", service=60).json()["id"]
    lst = client.get(f"/api/reservations?station_id={st['id']}", headers=h)
    assert lst.status_code == 200
    items = lst.json()
    assert rid in [x["id"] for x in items]
    assert all(x["station_id"] == st["id"] for x in items)
    d = client.get(f"/api/reservations/{rid}", headers=h)
    assert d.status_code == 200 and d.json()["id"] == rid
    assert client.get("/api/reservations/999999", headers=h).status_code == 404


def test_recommend_scored_and_filtered():
    h = _headers()
    near = _new_station(h, battery_ready=1, recharge_minutes=0, status="running", latitude=0.0, longitude=0.0)
    far = _new_station(h, battery_ready=1, recharge_minutes=0, status="running", latitude=1.0, longitude=1.0)
    maint = _new_station(h, battery_ready=5, recharge_minutes=0, status="maintenance", latitude=0.0, longitude=0.0)
    full = _new_station(h, battery_ready=1, recharge_minutes=0, status="running", latitude=0.0, longitude=0.0)
    # 让 full 站在 08:00 时刻无可用电池
    vf = _new_vehicle(h)
    assert _reserve(h, vf["id"], full["id"], start="07:30", service=120).status_code == 201

    rec = client.get(f"/api/reservations/recommend?lat=0&lng=0&at={_t('08:00')}", headers=h)
    assert rec.status_code == 200
    items = rec.json()
    by_id = {x["station_id"]: x for x in items}

    # 运营且 08:00 可用 → 在列；维护中 / 可用为 0 → 不在列
    assert near["id"] in by_id and far["id"] in by_id
    assert maint["id"] not in by_id and full["id"] not in by_id

    # 含距离与可用量字段；近站距离更小
    assert by_id[near["id"]]["distance_km"] < by_id[far["id"]]["distance_km"]
    assert "available" in by_id[near["id"]] and "score" in by_id[near["id"]]

    # 评分整体降序；可用量相同的情况下近站排在远站前
    scores = [x["score"] for x in items]
    assert scores == sorted(scores, reverse=True)
    ids = [x["station_id"] for x in items]
    assert ids.index(near["id"]) < ids.index(far["id"])


def _waitlist(h, vehicle_id, station_id, start, service=60):
    return client.post(
        "/api/reservations",
        json={
            "vehicle_id": vehicle_id,
            "station_id": station_id,
            "start_at": _t(start),
            "service_minutes": service,
            "waitlist": True,
        },
        headers=h,
    )


def test_reschedule_frees_and_revalidates():
    h = _headers()
    st = _new_station(h, battery_ready=1, recharge_minutes=0)
    v1, v2 = _new_vehicle(h), _new_vehicle(h)
    r1 = _reserve(h, v1["id"], st["id"], start="08:00", service=60)
    assert r1.status_code == 201
    rid1 = r1.json()["id"]
    # 改期到 [10:00,11:00)
    rs = client.post(
        f"/api/reservations/{rid1}/reschedule",
        json={"start_at": _t("10:00"), "service_minutes": 60},
        headers=h,
    )
    assert rs.status_code == 200, rs.text
    assert rs.json()["status"] == "reserved"
    # 原 08:00 窗口已释放，另一辆车可成功预约
    r2 = _reserve(h, v2["id"], st["id"], start="08:00", service=60)
    assert r2.status_code == 201
    rid2 = r2.json()["id"]
    # 把 r2 改期到与 r1 冲突的 [10:30,11:30) → 409
    bad = client.post(
        f"/api/reservations/{rid2}/reschedule",
        json={"start_at": _t("10:30"), "service_minutes": 60},
        headers=h,
    )
    assert bad.status_code == 409
    # 完成后不可再改期
    assert client.post(f"/api/reservations/{rid2}/complete", json={"soc_before": 5.0}, headers=h).status_code == 200
    assert client.post(
        f"/api/reservations/{rid2}/reschedule",
        json={"start_at": _t("14:00"), "service_minutes": 60},
        headers=h,
    ).status_code == 409


def test_waitlist_and_auto_promote():
    h = _headers()
    st = _new_station(h, battery_ready=1, recharge_minutes=0)
    v1, v2, v3 = _new_vehicle(h), _new_vehicle(h), _new_vehicle(h)
    r1 = _reserve(h, v1["id"], st["id"], start="08:00", service=60)
    assert r1.status_code == 201
    # 容量满时带 waitlist 进候补
    wl = _waitlist(h, v2["id"], st["id"], start="08:30", service=60)
    assert wl.status_code == 201
    assert wl.json()["status"] == "waitlisted"
    rid2 = wl.json()["id"]
    # 不带 waitlist 仍 409
    assert _reserve(h, v3["id"], st["id"], start="08:30", service=60).status_code == 409
    # 取消 r1 → 自动递补 r2
    assert client.post(f"/api/reservations/{r1.json()['id']}/cancel", headers=h).status_code == 200
    assert client.get(f"/api/reservations/{rid2}", headers=h).json()["status"] == "reserved"


def test_waitlist_fifo_partial_promote():
    h = _headers()
    st = _new_station(h, battery_ready=1, recharge_minutes=0)
    v1, v2, v3 = _new_vehicle(h), _new_vehicle(h), _new_vehicle(h)
    r1 = _reserve(h, v1["id"], st["id"], start="08:00", service=60)
    assert r1.status_code == 201
    w2 = _waitlist(h, v2["id"], st["id"], start="08:30", service=60)
    w3 = _waitlist(h, v3["id"], st["id"], start="08:45", service=60)
    assert w2.status_code == 201 and w2.json()["status"] == "waitlisted"
    assert w3.status_code == 201 and w3.json()["status"] == "waitlisted"
    # 取消 r1：两条候补窗口互相重叠，1 块电池只能补 1 条，按 FIFO 补最早的 w2
    assert client.post(f"/api/reservations/{r1.json()['id']}/cancel", headers=h).status_code == 200
    assert client.get(f"/api/reservations/{w2.json()['id']}", headers=h).json()["status"] == "reserved"
    assert client.get(f"/api/reservations/{w3.json()['id']}", headers=h).json()["status"] == "waitlisted"


def test_next_available_on_capacity_reject():
    h = _headers()
    st = _new_station(h, battery_ready=1, recharge_minutes=0)
    v1, v2 = _new_vehicle(h), _new_vehicle(h)
    assert _reserve(h, v1["id"], st["id"], start="08:00", service=60).status_code == 201
    r = _reserve(h, v2["id"], st["id"], start="08:30", service=60)
    assert r.status_code == 409
    # 最早可容纳同等时长窗口的开始时刻 = v1 占用结束的 09:00
    assert r.json()["next_available_at"] == _t("09:00")


def test_timeline():
    h = _headers()
    st = _new_station(h, battery_ready=2, recharge_minutes=0)
    v1, v2, v3 = _new_vehicle(h), _new_vehicle(h), _new_vehicle(h)
    r1 = _reserve(h, v1["id"], st["id"], start="08:00", service=60)   # [08:00,09:00)
    r2 = _reserve(h, v2["id"], st["id"], start="08:30", service=90)   # [08:30,10:00)
    r3 = _reserve(h, v3["id"], st["id"], start="11:00", service=60)   # [11:00,12:00)
    assert r1.status_code == 201 and r2.status_code == 201 and r3.status_code == 201
    assert client.post(f"/api/reservations/{r3.json()['id']}/cancel", headers=h).status_code == 200
    tl = client.get(
        f"/api/reservations/timeline?station_id={st['id']}&from={_t('00:00')}&to={_t('23:00')}",
        headers=h,
    )
    assert tl.status_code == 200
    body = tl.json()
    res_ids = [i["reservation_id"] for i in body["intervals"]]
    assert r1.json()["id"] in res_ids and r2.json()["id"] in res_ids
    assert r3.json()["id"] not in res_ids  # 已取消不计入
    # [08:30,09:00) 内 r1、r2 同时占用 → 并发峰值 2
    assert body["peak"] == 2
