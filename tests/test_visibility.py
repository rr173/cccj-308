"""站点只看得见与本站有关的箱单、差异与更正理由。"""
from tests.conftest import DISPATCH, seed_box, setup_two_stations, station


def test_station_scoped_visibility(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S1")

    # S1 -> S2 的箱单，B2 缺箱后调度确认退回
    mf = c.post("/api/station/manifests", headers=station("S1"),
                json={"from_station": "S1", "to_station": "S2",
                      "boxes": [{"box_code": "B1", "seal_no": "S1"},
                                {"box_code": "B2", "seal_no": "S2"}]}
                ).json()["id"]
    c.post(f"/api/station/manifests/{mf}/opening",
           headers=station("S2"),
           json={"scans": [{"box_code": "B1"}]})
    c.post("/api/dispatch/confirm-return", headers=DISPATCH,
           json={"manifest_id": mf, "box_code": "B2",
                 "reason": "承运司机作证已退回 S1 仓库"})

    # S3 与该箱单无关：列表看不到，详情 403
    assert c.get("/api/station/manifests",
                 headers=station("S3")).json() == []
    r = c.get(f"/api/station/manifests/{mf}", headers=station("S3"))
    assert r.status_code == 403

    # S1、S2 都能在自己的事件流里看到该箱单及更正理由
    for st in ("S1", "S2"):
        events = c.get("/api/station/events",
                       headers=station(st)).json()
        assert any(e["manifest_id"] == mf for e in events)
    s1_events = c.get("/api/station/events",
                      headers=station("S1")).json()
    ret_event = next(e for e in s1_events
                     if e["event_type"] == "BOX_RETURN_CONFIRMED")
    assert "承运司机作证" in ret_event["reason"]

    # S3 的事件流里看不到任何与该交接有关的更正
    s3_events = c.get("/api/station/events",
                      headers=station("S3")).json()
    assert all(e["manifest_id"] != mf for e in s3_events)

    # 调度可以看全量
    all_events = c.get("/api/dispatch/events", headers=DISPATCH).json()
    assert len(all_events) > len(
        c.get("/api/station/events", headers=station("S1")).json())


def test_auth_required(client):
    c, _ = client
    assert c.get("/api/station/availability").status_code == 401
    assert c.post("/api/dispatch/stations",
                  json={"code": "X", "name": "x"}).status_code == 401
    assert c.get("/api/dispatch/stations",
                 headers={"X-Dispatch-Token": "wrong"}).status_code == 403
    assert c.get("/health").status_code == 200
