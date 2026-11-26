"""箱单外实物隔离与调度跨单确认。"""
from tests.conftest import DISPATCH, seed_box, setup_two_stations, station


def _ship(c, boxes, frm="S1", to="S2"):
    return c.post("/api/station/manifests", headers=station(frm),
                  json={"from_station": frm, "to_station": to,
                        "boxes": [{"box_code": b, "seal_no": f"SE-{b}"}
                                  for b in boxes]}).json()["id"]


def test_extra_box_quarantine_does_not_touch_books(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")   # 箱单内
    seed_box(c, "B9", "S3")   # 账面在 S3 可用的箱，实物却出现在 S2
    mf_id = _ship(c, ["B1"])

    r = c.post(f"/api/station/manifests/{mf_id}/opening",
               headers=station("S2"),
               json={"scans": [
                   {"box_code": "B1"},
                   {"box_code": "B9"},        # 别站可用箱
                   {"box_code": "GHOST-1"},   # 系统中不存在的箱号
               ]})
    assert r.status_code == 201, r.text
    body = r.json()
    assert set(body["extra_quarantined"]) == {"B9", "GHOST-1"}
    assert body["already_available_rejected"] == ["B9"]

    # B9 账面仍是 S3 的可用箱，没有被扫描冲掉
    s3 = c.get("/api/station/availability",
               headers=station("S3")).json()
    assert s3["boxes"] == ["B9"]
    s2 = c.get("/api/station/availability",
               headers=station("S2")).json()
    assert "B9" not in s2["boxes"] and "GHOST-1" not in s2["boxes"]

    quar = c.get("/api/station/quarantine",
                 headers=station("S2")).json()
    assert {q["box_code"] for q in quar} == {"B9", "GHOST-1"}
    assert all(q["status"] == "QUARANTINED" for q in quar)


def test_cross_manifest_confirm_releases_quarantine(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S1")
    seed_box(c, "B3", "S1")

    # 箱单 1：B1+B2 发往 S2，开封只收到 B1，B2 缺箱
    mf1 = _ship(c, ["B1", "B2"])
    c.post(f"/api/station/manifests/{mf1}/opening",
           headers=station("S2"),
           json={"scans": [{"box_code": "B1"}]})

    # 箱单 2：B3 发往 S2，开封实收 B3，同时扫到箱单外的 B2 -> 隔离
    mf2 = _ship(c, ["B3"])
    r = c.post(f"/api/station/manifests/{mf2}/opening",
               headers=station("S2"),
               json={"scans": [{"box_code": "B3"}, {"box_code": "B2"}]})
    assert r.status_code == 201
    qid = next(q["id"] for q in c.get("/api/station/quarantine",
                                      headers=station("S2")).json()
               if q["box_code"] == "B2")

    # 错误来处：mf2 自己（本箱单不含该缺箱）
    r = c.post("/api/dispatch/confirm-cross", headers=DISPATCH,
               json={"quarantine_id": qid,
                     "source_manifest_id": mf2,
                     "reason": "试错"})
    assert r.status_code == 400

    # 正确跨单确认：B2 是 mf1 的缺箱
    r = c.post("/api/dispatch/confirm-cross", headers=DISPATCH,
               json={"quarantine_id": qid,
                     "source_manifest_id": mf1,
                     "reason": "核实为 mf1 漏装错发的 B2"})
    assert r.status_code == 200, r.text

    # B2 在 S2 恰好一处可用
    s2 = c.get("/api/station/availability",
               headers=station("S2")).json()
    assert "B2" in s2["boxes"]
    # 原缺箱行项已跨单结清，mf1 关单
    d1 = c.get(f"/api/dispatch/manifests/{mf1}",
               headers=DISPATCH).json()
    assert d1["status"] == "CLOSED"
    assert next(l for l in d1["lines"]
                if l["box_code"] == "B2")["status"] == "CROSS_RESOLVED"
    # 隔离记录已释放
    q = next(q for q in c.get("/api/dispatch/quarantine",
                              headers=DISPATCH).json() if q["id"] == qid)
    assert q["status"] == "RELEASED"

    # 隔离记录不能重复释放
    r = c.post("/api/dispatch/confirm-cross", headers=DISPATCH,
               json={"quarantine_id": qid,
                     "source_manifest_id": mf1, "reason": "重复"})
    assert r.status_code == 409

    # 此后再补扫 mf1 的 B2 必须拒绝，保证一箱只有一处可用
    r = c.post(f"/api/station/manifests/{mf1}/supplement",
               headers=station("S2"),
               json={"scans": [{"box_code": "B2"}]})
    assert r.status_code == 409


def test_unknown_box_cannot_be_released(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    mf = _ship(c, ["B1"])
    c.post(f"/api/station/manifests/{mf}/opening",
           headers=station("S2"),
           json={"scans": [{"box_code": "B1"},
                           {"box_code": "GHOST-9"}]})
    qid = next(q["id"] for q in c.get("/api/station/quarantine",
                                      headers=station("S2")).json()
               if q["box_code"] == "GHOST-9")

    # 没有任何箱单含 GHOST-9，无法确认来处，必须继续隔离
    r = c.post("/api/dispatch/confirm-cross", headers=DISPATCH,
               json={"quarantine_id": qid,
                     "source_manifest_id": mf,
                     "reason": "找不到来处也想入库"})
    assert r.status_code == 400
    # 隔离箱没有自行变成可用箱
    boxes = c.get("/api/dispatch/boxes", headers=DISPATCH).json()
    assert all(b["code"] != "GHOST-9" or b["state"] != "AVAILABLE"
               for b in boxes)
    q = next(q for q in c.get("/api/dispatch/quarantine",
                              headers=DISPATCH).json() if q["id"] == qid)
    assert q["status"] == "QUARANTINED"


def test_quarantine_visibility_is_station_scoped(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S3")
    mf = _ship(c, ["B1"])
    c.post(f"/api/station/manifests/{mf}/opening",
           headers=station("S2"),
           json={"scans": [{"box_code": "B1"}, {"box_code": "B2"}]})

    # S3 看不到 S2 的隔离记录
    assert c.get("/api/station/quarantine",
                 headers=station("S3")).json() == []
    assert len(c.get("/api/station/quarantine",
                     headers=station("S2")).json()) == 1
