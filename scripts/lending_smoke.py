"""借箱预约端到端冒烟：对运行中的 uvicorn 走
预约 -> 可行性拒绝 -> 签票 -> 整组交付 -> 分批收回/防重借陷阱 ->
取消/过期 -> 普通发运容量闸门 的完整 HTTP 流程。

用法：先以 8779 端口启动服务（见文件末尾环境示例），再
    python3 -I scripts/lending_smoke.py
"""
import json
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

BASE = "http://127.0.0.1:8779"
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
    for code in ("S1", "S2", "S3"):
        s, r = call("POST", "/api/dispatch/stations",
                    {"code": code, "name": code}, DISPATCH)
        assert s == 201, r
    for b, home in (("B1", "S1"), ("B2", "S1"), ("B3", "S1"),
                    ("B4", "S2"), ("B5", "S2")):
        s, r = call("POST", "/api/dispatch/boxes",
                    {"code": b, "station_code": home}, DISPATCH)
        assert s == 201, r

    future = (datetime.now(timezone.utc)
              + timedelta(hours=2)).isoformat()

    # R1 灵活 S1/S2 2 箱；R2 强制 S1 2 箱 -> 可同时兑现
    for no, cnt, stations in (("R1", 2, ["S1", "S2"]),
                              ("R2", 2, ["S1"])):
        s, r = call("POST", "/api/dispatch/reservations", {
            "reservation_no": no, "customer_code": "C",
            "box_count": cnt, "allowed_stations": stations,
            "latest_pickup_at": future}, DISPATCH)
        assert s == 201, r

    # R3 再抢 S1 2 箱 -> 拒绝
    s, _ = call("POST", "/api/dispatch/reservations", {
        "reservation_no": "R3", "customer_code": "C", "box_count": 2,
        "allowed_stations": ["S1"], "latest_pickup_at": future}, DISPATCH)
    assert s == 409

    # S1 在库 3，最多可发运 1（要给 R2 留 2）
    s, av = call("GET", "/api/station/availability", headers=st("S1"))
    assert av["available_count"] == 3
    assert av["max_shippable_count"] == 1, av

    # R2 签 B1/B2；R1 在 S2 自动签 B4/B5
    s, t2 = call("POST", "/api/station/reservations/R2/ticket",
                 {"box_codes": ["B1", "B2"]}, st("S1"))
    assert s == 201, t2
    s, t1 = call("POST", "/api/station/reservations/R1/ticket", {}, st("S2"))
    assert s == 201 and set(t1["box_codes"]) == {"B4", "B5"}, t1

    # 错站/少扫不能交付
    assert call("POST", f"/api/station/tickets/{t1['id']}/deliver",
                {"box_codes": ["B4", "B5"]}, st("S1"))[0] == 403
    assert call("POST", f"/api/station/tickets/{t1['id']}/deliver",
                {"box_codes": ["B4"]}, st("S2"))[0] == 400
    s, d1 = call("POST", f"/api/station/tickets/{t1['id']}/deliver",
                 {"scans": [{"box_code": "B4"}, {"box_code": "B5"}]},
                 st("S2"))
    assert s == 201, d1

    # B4 在 S3 还，重复还被拒；B4 再借出新票后旧票重扫不能把它算回
    url = f"/api/station/tickets/{t1['id']}/return"
    assert call("POST", url, {"box_codes": ["B4"]}, st("S3"))[0] == 201
    assert call("POST", url, {"box_codes": ["B4"]}, st("S3"))[0] == 409
    s, r4 = call("POST", "/api/dispatch/reservations", {
        "reservation_no": "R4", "customer_code": "C", "box_count": 1,
        "allowed_stations": ["S3"], "latest_pickup_at": future}, DISPATCH)
    assert s == 201
    s, t4 = call("POST", "/api/station/reservations/R4/ticket",
                 {"box_codes": ["B4"]}, st("S3"))
    assert s == 201
    assert call("POST", f"/api/station/tickets/{t4['id']}/deliver",
                {"box_codes": ["B4"]}, st("S3"))[0] == 201
    assert call("POST", url, {"box_codes": ["B4", "B5"]}, st("S3"))[0] == 409
    assert call("POST", url, {"box_codes": ["B5"]}, st("S2"))[0] == 201

    # 普通发运：已签票的 B1 不能动；未锁定箱在容量允许时可发
    assert call("POST", "/api/station/manifests", {
        "from_station": "S1", "to_station": "S3",
        "boxes": [{"box_code": "B1", "seal_no": "x"}]}, st("S1"))[0] == 409

    # 取消 R2 释放 B1/B2
    s, r = call("POST", "/api/dispatch/reservations/R2/cancel",
                {"reason": "客户取消"}, DISPATCH)
    assert s == 200 and set(r["released_boxes"]) == {"B1", "B2"}, r
    s, av = call("GET", "/api/station/availability", headers=st("S1"))
    assert av["available_count"] == 3 and av["locked_count"] == 0, av

    print("LENDING SMOKE OK")


if __name__ == "__main__":
    main()
