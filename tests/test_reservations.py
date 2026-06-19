"""换电预约与电池库存预留 —— 功能测试。

本文件描述「换电预约」新功能应有的行为，是该功能的验收契约。
在功能实现前，这些用例会失败；实现完成后，连同既有 tests/test_api.py 应全部通过。

约定的接口（均需登录鉴权）：
- POST   /api/reservations                  创建预约（对站点满电电池做预留/占用）
- GET    /api/reservations                  列表，支持 ?station_id= &vehicle_id= &status= 过滤
- GET    /api/reservations/{id}             预约详情
- POST   /api/reservations/{id}/cancel      取消预约（释放占用）
- POST   /api/reservations/{id}/complete    核销预约（联动换电：建记录、扣电池、更新车辆 SOC）
- GET    /api/reservations/recommend        推荐可预约站点（运营中且有可约容量，按可约数降序）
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


def _new_station(h: dict, battery_ready: int = 3, slot_total: int = 10, status: str = "running") -> dict:
    r = client.post(
        "/api/stations",
        json={
            "name": f"预约测试站{uuid.uuid4().hex[:6]}",
            "address": "测试地址",
            "slot_total": slot_total,
            "battery_ready": battery_ready,
            "status": status,
        },
        headers=h,
    )
    assert r.status_code == 201, r.text
    return r.json()


def _new_vehicle(h: dict, soc: float = 10.0) -> dict:
    r = client.post(
        "/api/vehicles",
        json={"plate": f"沪R{uuid.uuid4().hex[:5]}", "model": "预约测试车", "current_soc": soc},
        headers=h,
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_reservations_requires_auth():
    # 未登录访问受保护资源应被拦截
    assert client.get("/api/reservations").status_code == 401


def test_create_reservation_basic():
    h = _headers()
    st = _new_station(h, battery_ready=3)
    v = _new_vehicle(h)
    r = client.post("/api/reservations", json={"vehicle_id": v["id"], "station_id": st["id"]}, headers=h)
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
    assert client.post("/api/reservations", json={"vehicle_id": 999999, "station_id": st["id"]}, headers=h).status_code == 404
    assert client.post("/api/reservations", json={"vehicle_id": v["id"], "station_id": 999999}, headers=h).status_code == 404


def test_cannot_reserve_non_running_station():
    h = _headers()
    st = _new_station(h, battery_ready=3, status="maintenance")
    v = _new_vehicle(h)
    r = client.post("/api/reservations", json={"vehicle_id": v["id"], "station_id": st["id"]}, headers=h)
    assert r.status_code == 422


def test_reservation_holds_capacity():
    """有效预约会占用站点满电电池库存：可约数 = battery_ready - 进行中预约数。"""
    h = _headers()
    st = _new_station(h, battery_ready=2)
    v1, v2, v3 = _new_vehicle(h), _new_vehicle(h), _new_vehicle(h)
    assert client.post("/api/reservations", json={"vehicle_id": v1["id"], "station_id": st["id"]}, headers=h).status_code == 201
    assert client.post("/api/reservations", json={"vehicle_id": v2["id"], "station_id": st["id"]}, headers=h).status_code == 201
    # 容量被两条预约占满，第三条应被拒绝（可预约电池不足）
    r3 = client.post("/api/reservations", json={"vehicle_id": v3["id"], "station_id": st["id"]}, headers=h)
    assert r3.status_code == 409


def test_cancel_releases_hold():
    h = _headers()
    st = _new_station(h, battery_ready=1)
    v1, v2 = _new_vehicle(h), _new_vehicle(h)
    r1 = client.post("/api/reservations", json={"vehicle_id": v1["id"], "station_id": st["id"]}, headers=h)
    assert r1.status_code == 201
    rid = r1.json()["id"]
    # 容量已被占满
    assert client.post("/api/reservations", json={"vehicle_id": v2["id"], "station_id": st["id"]}, headers=h).status_code == 409
    # 取消后释放占用，可再次预约
    c = client.post(f"/api/reservations/{rid}/cancel", headers=h)
    assert c.status_code == 200 and c.json()["status"] == "cancelled"
    assert client.post("/api/reservations", json={"vehicle_id": v2["id"], "station_id": st["id"]}, headers=h).status_code == 201


def test_vehicle_cannot_double_book():
    h = _headers()
    st = _new_station(h, battery_ready=5)
    v = _new_vehicle(h)
    assert client.post("/api/reservations", json={"vehicle_id": v["id"], "station_id": st["id"]}, headers=h).status_code == 201
    # 同一车辆已有进行中的预约，再次预约应被拒绝
    dup = client.post("/api/reservations", json={"vehicle_id": v["id"], "station_id": st["id"]}, headers=h)
    assert dup.status_code == 409


def test_complete_performs_swap_and_updates_state():
    h = _headers()
    st = _new_station(h, battery_ready=2)
    v = _new_vehicle(h, soc=10.0)
    r = client.post(
        "/api/reservations",
        json={"vehicle_id": v["id"], "station_id": st["id"], "planned_soc_after": 100.0},
        headers=h,
    )
    assert r.status_code == 201
    rid = r.json()["id"]
    before_swaps = len(client.get("/api/swaps", headers=h).json())

    comp = client.post(f"/api/reservations/{rid}/complete", json={"soc_before": 10.0}, headers=h)
    assert comp.status_code == 200, comp.text
    body = comp.json()
    assert body["status"] == "completed"
    assert body["swap_record_id"] is not None
    assert body["completed_at"] is not None

    # 站点满电电池 -1
    s_after = client.get(f"/api/stations/{st['id']}", headers=h).json()
    assert s_after["battery_ready"] == 2 - 1
    # 车辆电量更新为换电后电量
    v_after = client.get(f"/api/vehicles/{v['id']}", headers=h).json()
    assert v_after["current_soc"] == 100.0
    # 新增一条换电记录
    after_swaps = len(client.get("/api/swaps", headers=h).json())
    assert after_swaps == before_swaps + 1


def test_cannot_complete_or_cancel_twice():
    h = _headers()
    st = _new_station(h, battery_ready=2)
    v = _new_vehicle(h, soc=10.0)
    rid = client.post("/api/reservations", json={"vehicle_id": v["id"], "station_id": st["id"]}, headers=h).json()["id"]
    assert client.post(f"/api/reservations/{rid}/complete", json={"soc_before": 10.0}, headers=h).status_code == 200
    # 终态预约不可再次核销或取消
    assert client.post(f"/api/reservations/{rid}/complete", json={"soc_before": 10.0}, headers=h).status_code == 409
    assert client.post(f"/api/reservations/{rid}/cancel", headers=h).status_code == 409


def test_complete_invalid_soc():
    h = _headers()
    st = _new_station(h, battery_ready=2)
    v = _new_vehicle(h, soc=10.0)
    rid = client.post(
        "/api/reservations",
        json={"vehicle_id": v["id"], "station_id": st["id"], "planned_soc_after": 40.0},
        headers=h,
    ).json()["id"]
    # 换电后电量需高于换电前电量，否则 422
    bad = client.post(f"/api/reservations/{rid}/complete", json={"soc_before": 60.0}, headers=h)
    assert bad.status_code == 422


def test_list_filter_and_detail():
    h = _headers()
    st = _new_station(h, battery_ready=3)
    v = _new_vehicle(h)
    rid = client.post("/api/reservations", json={"vehicle_id": v["id"], "station_id": st["id"]}, headers=h).json()["id"]

    lst = client.get(f"/api/reservations?station_id={st['id']}", headers=h)
    assert lst.status_code == 200
    items = lst.json()
    assert rid in [x["id"] for x in items]
    assert all(x["station_id"] == st["id"] for x in items)

    d = client.get(f"/api/reservations/{rid}", headers=h)
    assert d.status_code == 200 and d.json()["id"] == rid
    assert client.get("/api/reservations/999999", headers=h).status_code == 404


def test_recommend_lists_available_running_stations():
    h = _headers()
    st_run = _new_station(h, battery_ready=2, status="running")
    st_maint = _new_station(h, battery_ready=5, status="maintenance")
    rec = client.get("/api/reservations/recommend", headers=h)
    assert rec.status_code == 200
    items = rec.json()
    rec_ids = [x["station_id"] for x in items]
    # 运营中且有可约容量的站点应出现；维护中的不应出现
    assert st_run["id"] in rec_ids
    assert st_maint["id"] not in rec_ids
    # 每项含 available 字段，且整体按 available 降序
    avails = [x["available"] for x in items]
    assert avails == sorted(avails, reverse=True)
