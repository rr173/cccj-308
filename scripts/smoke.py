"""端到端冒烟脚本：对运行中的 uvicorn 走完整业务流。"""
import json
import urllib.request

BASE = "http://127.0.0.1:8777"
DISPATCH = {"X-Dispatch-Token": "dispatch-secret"}


def call(method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def st(code):
    return {"X-Station-Code": code}


def main():
    # 1. 建站点和箱
    for code, name in (("S1", "一站"), ("S2", "二站"), ("S3", "三站")):
        s, r = call("POST", "/api/dispatch/stations",
                    {"code": code, "name": name}, DISPATCH)
        assert s == 201, r
    for b in ("B1", "B2", "B3", "B9"):
        home = "S3" if b == "B9" else "S1"
        s, r = call("POST", "/api/dispatch/boxes",
                    {"code": b, "station_code": home}, DISPATCH)
        assert s == 201, r

    # 2. S1 制单发运 B1/B2，发出即扣库存
    s, mf = call("POST", "/api/station/manifests",
                 {"from_station": "S1", "to_station": "S2",
                  "boxes": [{"box_code": "B1", "seal_no": "SL1"},
                            {"box_code": "B2", "seal_no": "SL2"}]},
                 st("S1"))
    assert s == 201, mf
    mf1 = mf["id"]
    s, avail = call("GET", "/api/station/availability", headers=st("S1"))
    assert avail["available_count"] == 1, avail  # 剩 B3

    # 3. 首次开封：实收 B1，B2 缺箱，另扫到箱单外的 B9
    s, op = call("POST", f"/api/station/manifests/{mf1}/opening",
                 {"scans": [{"box_code": "B1"}, {"box_code": "B9"}]},
                 st("S2"))
    assert s == 201 and op["missing"] == ["B2"], op
    assert op["extra_quarantined"] == ["B9"]
    assert op["already_available_rejected"] == ["B9"]

    # 4. 重复开封被拒
    s, err = call("POST", f"/api/station/manifests/{mf1}/opening",
                  {"scans": [{"box_code": "B1"}]}, st("S2"))
    assert s == 409, err

    # 5. B9 账面仍是 S3 可用，没被冲掉
    s, avail = call("GET", "/api/station/availability", headers=st("S3"))
    assert avail["boxes"] == ["B9"], avail

    # 6. 第二张箱单 B3 发运并正常实收
    s, mf2 = call("POST", "/api/station/manifests",
                  {"from_station": "S1", "to_station": "S2",
                   "boxes": [{"box_code": "B3", "seal_no": "SL3"}]},
                  st("S1"))
    mf2 = mf2["id"]
    s, op2 = call("POST", f"/api/station/manifests/{mf2}/opening",
                  {"scans": [{"box_code": "B3"}]}, st("S2"))
    assert s == 201 and op2["received"] == ["B3"]

    # 7. 调度跨单确认 B9？B9 不是任何箱单的缺箱 -> 拒绝，继续隔离
    s, qs = call("GET", "/api/station/quarantine", headers=st("S2"))
    q9 = next(q for q in qs if q["box_code"] == "B9")
    s, err = call("POST", "/api/dispatch/confirm-cross",
                  {"quarantine_id": q9["id"],
                   "source_manifest_id": mf2,
                   "reason": "无此缺箱"}, DISPATCH)
    assert s == 400, err

    # 8. B2 补扫入库，mf1 自动关单
    s, sup = call("POST", f"/api/station/manifests/{mf1}/supplement",
                  {"scans": [{"box_code": "B2"}], "note": "隔日找到"},
                  st("S2"))
    assert s == 201 and sup["manifest_status"] == "CLOSED", sup

    # 9. 最终库存核对
    s, s2av = call("GET", "/api/station/availability", headers=st("S2"))
    assert set(s2av["boxes"]) == {"B1", "B2", "B3"}, s2av
    s, s3av = call("GET", "/api/station/availability", headers=st("S3"))
    assert s3av["boxes"] == ["B9"], s3av

    # 10. 全站箱状态：没有任何箱重复可用
    s, boxes = call("GET", "/api/dispatch/boxes", headers=DISPATCH)
    available = [b for b in boxes if b["state"] == "AVAILABLE"]
    assert len(available) == len({b["code"] for b in available}) == 4

    # 11. 站点可见性
    s, s3mfs = call("GET", "/api/station/manifests", headers=st("S3"))
    assert s3mfs == [], s3mfs
    s, s2mfs = call("GET", "/api/station/manifests", headers=st("S2"))
    assert {m["id"] for m in s2mfs} == {mf1, mf2}

    print("SMOKE OK")
    print(json.dumps({"S2": s2av, "S3": s3av,
                      "quarantine": qs}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
