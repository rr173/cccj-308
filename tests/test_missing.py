"""缺箱待查：补扫入库、调度确认退回、重启后继续处理、重复补扫拒绝。"""
from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import DISPATCH, seed_box, setup_two_stations, station


def _ship(c, boxes, frm="S1", to="S2"):
    return c.post("/api/station/manifests", headers=station(frm),
                  json={"from_station": frm, "to_station": to,
                        "boxes": [{"box_code": b, "seal_no": f"SE-{b}"}
                                  for b in boxes]}).json()["id"]


def test_missing_then_supplement(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S1")
    mf_id = _ship(c, ["B1", "B2"])

    # 只扫到 B1：B2 缺箱待查
    r = c.post(f"/api/station/manifests/{mf_id}/opening",
               headers=station("S2"),
               json={"scans": [{"box_code": "B1", "seal_no": "SE-B1"}]})
    assert r.status_code == 201
    assert r.json()["missing"] == ["B2"]

    detail = c.get(f"/api/station/manifests/{mf_id}",
                   headers=station("S2")).json()
    assert detail["status"] == "OPENED"
    line_b2 = next(l for l in detail["lines"] if l["box_code"] == "B2")
    assert line_b2["status"] == "MISSING"
    # 缺箱不属于任何站
    box = next(b for b in c.get("/api/dispatch/boxes",
                                headers=DISPATCH).json() if b["code"] == "B2")
    assert box["state"] == "MISSING" and box["station_code"] is None

    # 补扫 B2，恢复 S2 可用
    r = c.post(f"/api/station/manifests/{mf_id}/supplement",
               headers=station("S2"),
               json={"scans": [{"box_code": "B2", "seal_no": "SE-B2"}],
                     "note": "次日找到"})
    assert r.status_code == 201, r.text
    assert r.json()["manifest_status"] == "CLOSED"
    assert c.get("/api/station/availability",
                 headers=station("S2")).json()["available_count"] == 2

    # 重复补扫同一箱不得二次入库
    r = c.post(f"/api/station/manifests/{mf_id}/supplement",
               headers=station("S2"),
               json={"scans": [{"box_code": "B2"}]})
    assert r.status_code == 409


def test_dispatch_confirm_return_to_sender(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    mf_id = _ship(c, ["B1"])
    c.post(f"/api/station/manifests/{mf_id}/opening",
           headers=station("S2"), json={"scans": []})

    # 站点无权做调度更正
    r = c.post("/api/dispatch/confirm-return",
               headers=station("S2"),
               json={"manifest_id": mf_id, "box_code": "B1",
                     "reason": "x"})
    assert r.status_code == 401

    r = c.post("/api/dispatch/confirm-return", headers=DISPATCH,
               json={"manifest_id": mf_id, "box_code": "B1",
                     "reason": "实物已随车退回 S1"})
    assert r.status_code == 200, r.text

    # 箱回到发送站可用，接收站没有
    s1 = c.get("/api/station/availability",
               headers=station("S1")).json()
    assert s1["available_count"] == 1 and s1["boxes"] == ["B1"]
    assert c.get("/api/station/availability",
                 headers=station("S2")).json()["available_count"] == 0

    detail = c.get(f"/api/dispatch/manifests/{mf_id}",
                   headers=DISPATCH).json()
    assert detail["status"] == "CLOSED"
    line = detail["lines"][0]
    assert line["status"] == "RESOLVED_MISSING"

    # 已结清的缺箱不能再补扫
    r = c.post(f"/api/station/manifests/{mf_id}/supplement",
               headers=station("S2"),
               json={"scans": [{"box_code": "B1"}]})
    assert r.status_code == 409


def test_unresolved_discrepancy_survives_restart(client):
    c, db_file = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S1")
    mf_id = _ship(c, ["B1", "B2"])
    c.post(f"/api/station/manifests/{mf_id}/opening",
           headers=station("S2"),
           json={"scans": [{"box_code": "B1"}]})

    # 模拟服务重启：新建 app 指向同一个 SQLite 文件
    app2 = create_app(db_file)
    with TestClient(app2) as c2:
        # 未结差异仍在
        detail = c2.get(f"/api/station/manifests/{mf_id}",
                        headers=station("S2")).json()
        assert detail["status"] == "OPENED"
        assert next(l for l in detail["lines"]
                    if l["box_code"] == "B2")["status"] == "MISSING"

        # 重启后继续补扫处理
        r = c2.post(f"/api/station/manifests/{mf_id}/supplement",
                    headers=station("S2"),
                    json={"scans": [{"box_code": "B2"}]})
        assert r.status_code == 201
        assert r.json()["manifest_status"] == "CLOSED"


def test_supplement_requires_opening_first(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    mf_id = _ship(c, ["B1"])
    r = c.post(f"/api/station/manifests/{mf_id}/supplement",
               headers=station("S2"),
               json={"scans": [{"box_code": "B1"}]})
    assert r.status_code == 409
