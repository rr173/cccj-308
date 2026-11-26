"""正常交接流程：发运即扣库存、实收恢复、重复开封拒绝、幂等重放。"""
from tests.conftest import DISPATCH, seed_box, setup_two_stations, station


def test_full_happy_path(client):
    c, _ = client
    setup_two_stations(client)
    for b in ("B1", "B2"):
        seed_box(c, b, "S1")

    # 发运前 S1 有 2 个可用箱
    avail = c.get("/api/station/availability", headers=station("S1")).json()
    assert avail["available_count"] == 2

    r = c.post(
        "/api/station/manifests",
        headers=station("S1"),
        json={
            "from_station": "S1",
            "to_station": "S2",
            "boxes": [
                {"box_code": "B1", "seal_no": "SEAL-1"},
                {"box_code": "B2", "seal_no": "SEAL-2"},
            ],
        },
    )
    assert r.status_code == 201, r.text
    mf = r.json()
    mf_id = mf["id"]
    assert mf["status"] == "IN_TRANSIT"

    # 发出后立即退出 S1 可用库存，且任何站都没有该箱可用
    assert c.get("/api/station/availability",
                 headers=station("S1")).json()["available_count"] == 0
    assert c.get("/api/station/availability",
                 headers=station("S2")).json()["available_count"] == 0
    box = c.get("/api/dispatch/boxes?state=IN_TRANSIT",
                headers=DISPATCH).json()
    assert {b["code"] for b in box} == {"B1", "B2"}

    # 非接收站不能开封
    r = c.post(f"/api/station/manifests/{mf_id}/opening",
               headers=station("S1"), json={"scans": []})
    assert r.status_code == 403

    # 接收站开封，全部实收
    r = c.post(
        f"/api/station/manifests/{mf_id}/opening",
        headers=station("S2"),
        json={"scans": [
            {"box_code": "B1", "seal_no": "SEAL-1"},
            {"box_code": "B2", "seal_no": "SEAL-2"},
        ]},
    )
    assert r.status_code == 201, r.text
    result = r.json()
    assert set(result["received"]) == {"B1", "B2"}
    assert result["missing"] == []
    assert result["extra_quarantined"] == []

    # S2 恢复 2 个可用箱，S1 仍为 0
    assert c.get("/api/station/availability",
                 headers=station("S2")).json()["available_count"] == 2
    assert c.get("/api/station/availability",
                 headers=station("S1")).json()["available_count"] == 0

    detail = c.get(f"/api/station/manifests/{mf_id}",
                   headers=station("S2")).json()
    assert detail["status"] == "CLOSED"  # 无差异自动关单
    assert all(l["status"] == "RECEIVED" for l in detail["lines"])


def test_duplicate_opening_rejected(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    mf_id = c.post("/api/station/manifests", headers=station("S1"),
                   json={"from_station": "S1", "to_station": "S2",
                         "boxes": [{"box_code": "B1", "seal_no": "S"}]}).json()["id"]

    r1 = c.post(f"/api/station/manifests/{mf_id}/opening",
                headers=station("S2"),
                json={"scans": [{"box_code": "B1"}]})
    assert r1.status_code == 201

    # 同一箱单第二次开封必须被拒，不能二次入库
    r2 = c.post(f"/api/station/manifests/{mf_id}/opening",
                headers=station("S2"),
                json={"scans": [{"box_code": "B1"}]})
    assert r2.status_code == 409
    assert "首次开封" in r2.json()["error"]["message"]

    avail = c.get("/api/station/availability",
                  headers=station("S2")).json()
    assert avail["available_count"] == 1


def test_idempotency_key_replay(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    payload = {"from_station": "S1", "to_station": "S2",
               "boxes": [{"box_code": "B1", "seal_no": "S"}]}
    h = {**station("S1"), "Idempotency-Key": "key-abc"}

    r1 = c.post("/api/station/manifests", headers=h, json=payload)
    r2 = c.post("/api/station/manifests", headers=h, json=payload)
    assert r1.status_code == r2.status_code == 201
    assert r1.json()["id"] == r2.json()["id"]
    # 只生成了一张箱单
    mfs = c.get("/api/dispatch/manifests", headers=DISPATCH).json()
    assert len(mfs) == 1


def test_cannot_ship_non_available_box(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    # S2 试图发运不属于自己的箱
    r = c.post("/api/station/manifests", headers=station("S2"),
               json={"from_station": "S2", "to_station": "S1",
                     "boxes": [{"box_code": "B1", "seal_no": "S"}]})
    assert r.status_code == 409
    # 在途箱不能被再次制单
    mf_id = c.post("/api/station/manifests", headers=station("S1"),
                   json={"from_station": "S1", "to_station": "S2",
                         "boxes": [{"box_code": "B1", "seal_no": "S"}]}).json()["id"]
    r = c.post("/api/station/manifests", headers=station("S1"),
               json={"from_station": "S1", "to_station": "S3",
                     "boxes": [{"box_code": "B1", "seal_no": "S2"}]})
    assert r.status_code == 409
    assert c.get(f"/api/station/manifests/{mf_id}",
                 headers=station("S1")).json()["status"] == "IN_TRANSIT"
