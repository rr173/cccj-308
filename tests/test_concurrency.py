"""竞争条件：补扫与调度退回同时发生时，一箱只能落一处可用。"""
import threading

from tests.conftest import DISPATCH, seed_box, setup_two_stations, station


def test_race_supplement_vs_return_confirm(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    mf_id = c.post(
        "/api/station/manifests", headers=station("S1"),
        json={"from_station": "S1", "to_station": "S2",
              "boxes": [{"box_code": "B1", "seal_no": "S"}]},
    ).json()["id"]
    c.post(f"/api/station/manifests/{mf_id}/opening",
           headers=station("S2"), json={"scans": []})

    results: list = []
    barrier = threading.Barrier(2)

    def supplement():
        barrier.wait()
        r = c.post(f"/api/station/manifests/{mf_id}/supplement",
                   headers=station("S2"),
                   json={"scans": [{"box_code": "B1"}]})
        results.append(("supplement", r.status_code))

    def return_confirm():
        barrier.wait()
        r = c.post("/api/dispatch/confirm-return", headers=DISPATCH,
                   json={"manifest_id": mf_id, "box_code": "B1",
                         "reason": "竞争测试：确认退回"})
        results.append(("return", r.status_code))

    t1 = threading.Thread(target=supplement)
    t2 = threading.Thread(target=return_confirm)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    statuses = dict(results)
    # 恰好一个成功，另一个因状态已被抢先改变而 409
    assert len(statuses) == 2
    assert 409 in statuses.values()
    assert any(v in (200, 201) for v in statuses.values()), results

    # 核心不变量：B1 恰好一处可用，总量不重不漏
    s1 = c.get("/api/station/availability",
               headers=station("S1")).json()["available_count"]
    s2 = c.get("/api/station/availability",
               headers=station("S2")).json()["available_count"]
    assert s1 + s2 == 1
    box = next(b for b in c.get("/api/dispatch/boxes",
                                headers=DISPATCH).json()
               if b["code"] == "B1")
    assert box["state"] == "AVAILABLE"

    # 行项只进入一种终态，没有被两个流程各写一次
    detail = c.get(f"/api/dispatch/manifests/{mf_id}",
                   headers=DISPATCH).json()
    assert detail["lines"][0]["status"] in (
        "RECEIVED", "RESOLVED_MISSING")


def test_race_two_supplements_same_box(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    mf_id = c.post(
        "/api/station/manifests", headers=station("S1"),
        json={"from_station": "S1", "to_station": "S2",
              "boxes": [{"box_code": "B1", "seal_no": "S"}]},
    ).json()["id"]
    c.post(f"/api/station/manifests/{mf_id}/opening",
           headers=station("S2"), json={"scans": []})

    results = []
    barrier = threading.Barrier(2)

    def fire():
        barrier.wait()
        r = c.post(f"/api/station/manifests/{mf_id}/supplement",
                   headers=station("S2"),
                   json={"scans": [{"box_code": "B1"}]})
        results.append(r.status_code)

    threads = [threading.Thread(target=fire) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(results) == [201, 409]
    assert c.get("/api/station/availability",
                 headers=station("S2")).json()["available_count"] == 1


def test_race_double_shipping_same_box(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    results = []
    barrier = threading.Barrier(2)

    def ship(to_station):
        barrier.wait()
        r = c.post("/api/station/manifests", headers=station("S1"),
                   json={"from_station": "S1", "to_station": to_station,
                         "boxes": [{"box_code": "B1", "seal_no": "S"}]})
        results.append(r.status_code)

    threads = [threading.Thread(target=ship, args=(s,))
               for s in ("S2", "S3")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(results) == [201, 409] or sorted(results) == [409, 201]
    assert c.get("/api/station/availability",
                 headers=station("S1")).json()["available_count"] == 0
