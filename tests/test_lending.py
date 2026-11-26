"""客户借箱：预约可行性、签票锁定、整组交付、分批收回、取消/过期释放、
普通发运容量闸门、可见性、竞争与重启持久化。"""
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.feasibility import Demand, can_fulfill, max_removable
from app.main import create_app
from tests.conftest import DISPATCH, seed_box, setup_two_stations, station


def future_dt(minutes=120):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


def past_dt():
    return (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()


def make_reservation(c, no="R1", customer="C1", count=1, stations=("S1",),
                     deadline=None, expected=201):
    r = c.post("/api/dispatch/reservations", headers=DISPATCH, json={
        "reservation_no": no,
        "customer_code": customer,
        "box_count": count,
        "allowed_stations": list(stations),
        "latest_pickup_at": deadline or future_dt(),
    })
    assert r.status_code == expected, r.text
    return r


def ship(c, boxes, frm="S1", to="S2"):
    return c.post("/api/station/manifests", headers=station(frm),
                  json={"from_station": frm, "to_station": to,
                        "boxes": [{"box_code": b, "seal_no": f"SE-{b}"}
                                  for b in boxes]})


# ---------------- 可行性求解器（含贪心陷阱） ----------------

def test_solver_greedy_trap_and_backtracking():
    # R-forced-S1 must take 2 at S1; flexible R must then fit S2.
    demands = [
        Demand("flex", 2, [0, 1]),
        Demand("forced", 2, [0]),
    ]
    assert can_fulfill(demands, [3, 2]) is True
    # S2 empty -> total 4 on S1(3): impossible
    assert can_fulfill(demands, [3, 0]) is False
    # 贪心先把 flex 放 S1 会误判；DFS 回溯后仍可行
    demands2 = [Demand("a", 2, [0, 1]), Demand("b", 2, [0, 1]),
                Demand("c", 1, [0])]
    assert can_fulfill(demands2, [3, 2]) is True
    assert max_removable(demands, [3, 2], 0) == 1
    assert max_removable(demands, [3, 2], 1) == 0


# ---------------- 预约确认/拒绝 ----------------

def test_reservation_confirm_and_global_conflict(client):
    c, _ = client
    setup_two_stations(client)
    for b in ("B1", "B2", "B3"):
        seed_box(c, b, "S1")
    seed_box(c, "B4", "S2")
    seed_box(c, "B5", "S2")

    make_reservation(c, "R1", count=2, stations=("S1", "S2"))
    # S1 3 箱：R2 独占 S1 2 箱后，R1 可去 S2 取 2 箱 -> 可同时兑现
    make_reservation(c, "R2", count=2, stations=("S1",))
    # R3 也要 S1 2 箱：S1 容量不足以同时满足 R2+R3，且 R3 不允许 S2
    make_reservation(c, "R3", count=2, stations=("S1",), expected=409)

    # 被拒预约不落库、不占需求：列表只有 R1 R2
    nos = {r["reservation_no"]
           for r in c.get("/api/dispatch/reservations",
                          headers=DISPATCH).json()}
    assert nos == {"R1", "R2"}


def test_duplicate_reservation_no_does_not_double_count(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    payload = {
        "reservation_no": "RDUP", "customer_code": "C", "box_count": 1,
        "allowed_stations": ["S1"], "latest_pickup_at": future_dt(),
    }
    r1 = c.post("/api/dispatch/reservations", headers=DISPATCH, json=payload)
    assert r1.status_code == 201
    # 无幂等键的同号重复录入：按业务唯一键冲突拒绝（与站点/箱号重复一致）
    r2 = c.post("/api/dispatch/reservations", headers=DISPATCH, json=payload)
    assert r2.status_code == 409
    changed = {**payload, "box_count": 2}
    r3 = c.post("/api/dispatch/reservations", headers=DISPATCH, json=changed)
    assert r3.status_code == 409
    # 只有一条预约，容量只算一个 1 箱需求：S1 最多可发 0
    rows = c.get("/api/dispatch/reservations",
                 headers=DISPATCH).json()
    assert len(rows) == 1 and rows[0]["reservation_no"] == "RDUP"
    av = c.get("/api/station/availability",
               headers=station("S1")).json()
    assert av["available_count"] == 1
    assert av["max_shippable_count"] == 0


def test_reservation_idempotency_key_replay(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    body = {"reservation_no": "RK", "customer_code": "C", "box_count": 1,
            "allowed_stations": ["S1"], "latest_pickup_at": future_dt()}
    h = {**DISPATCH, "Idempotency-Key": "res-key-1"}
    r1 = c.post("/api/dispatch/reservations", headers=h, json=body)
    r2 = c.post("/api/dispatch/reservations", headers=h, json=body)
    assert r1.json()["id"] == r2.json()["id"]
    assert len(c.get("/api/dispatch/reservations",
                     headers=DISPATCH).json()) == 1


def test_only_confirmed_in_station_boxes_count(client):
    c, _ = client
    setup_two_stations(client)
    for b in ("B1", "B2"):
        seed_box(c, b, "S1")
    # B1 发往 S2 在途；S1 只剩 B2
    assert ship(c, ["B1"]).status_code == 201
    # 在途箱不能预支：S1 仅 1 箱，预约 2 箱允许 S1/S2 也不行（S2 0、B1 在途）
    make_reservation(c, "R1", count=2, stations=("S1", "S2"), expected=409)
    # 开封但不扫 -> B1 MISSING 待查，仍不可用
    mf = c.get("/api/dispatch/manifests", headers=DISPATCH).json()[0]["id"]
    c.post(f"/api/station/manifests/{mf}/opening",
           headers=station("S2"), json={"scans": []})
    make_reservation(c, "R2", count=1, stations=("S2",), expected=409)
    # 隔离的未知箱不生成可用量
    c.post(f"/api/station/manifests/{mf}/supplement",
           headers=station("S2"), json={"scans": [{"box_code": "B1"}]})
    # B1 补扫后 S2 有 1 可用，R2 现在可确认
    make_reservation(c, "R3", count=1, stations=("S2",))


# ---------------- 签票 ----------------

def test_issue_ticket_locks_boxes_and_others_still_feasible(client):
    c, _ = client
    setup_two_stations(client)
    for b in ("B1", "B2", "B3"):
        seed_box(c, b, "S1")
    seed_box(c, "B4", "S2")
    seed_box(c, "B5", "S2")
    make_reservation(c, "R1", count=2, stations=("S1", "S2"))
    make_reservation(c, "R2", count=1, stations=("S1",))

    # 锁定 S1 的 B1：只锁 1 箱但预约要 2 箱 -> 400
    r = c.post("/api/station/reservations/R1/ticket",
               headers=station("S1"), json={"box_codes": ["B1"]})
    assert r.status_code == 400

    # 正确锁 B1 B2：锁后 R2 仍可用 B3 兑现 -> 201
    r = c.post("/api/station/reservations/R1/ticket",
               headers=station("S1"), json={"box_codes": ["B1", "B2"]})
    assert r.status_code == 201, r.text
    ticket = r.json()
    assert set(ticket["box_codes"]) == {"B1", "B2"}

    av = c.get("/api/station/availability",
               headers=station("S1")).json()
    assert av["available_count"] == 1
    assert set(av["boxes"]) == {"B3"}
    assert av["locked_count"] == 2
    assert av["in_stock_count"] == 3

    # 已签票预约不允许重复签票
    r = c.post("/api/station/reservations/R1/ticket",
               headers=station("S1"), json={})
    assert r.status_code == 409


def test_failed_ticket_keeps_reservation_unsigned(client):
    c, _ = client
    setup_two_stations(client)
    # S1、S2 各 2 箱：全局可行解是 R2(forced S1) 用 S1，R1 用 S2
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S1")
    seed_box(c, "B3", "S2")
    seed_box(c, "B4", "S2")
    make_reservation(c, "R1", count=2, stations=("S1", "S2"))
    make_reservation(c, "R2", count=2, stations=("S1",))
    # R1 偏要在 S1 签走 2 箱 -> R2 无法兑现 -> 签票被拒
    r = c.post("/api/station/reservations/R1/ticket",
               headers=station("S1"), json={"box_codes": ["B1", "B2"]})
    assert r.status_code == 409
    # 预约仍在、仍 CONFIRMED、未签票，可改到 S2 签票
    detail = c.get("/api/dispatch/reservations/R1",
                   headers=DISPATCH).json()
    assert detail["status"] == "CONFIRMED"
    assert detail["ticket_id"] is None and detail["ticketed"] is False
    # 箱没有被半锁定
    av = c.get("/api/station/availability",
               headers=station("S1")).json()
    assert av["locked_count"] == 0 and av["available_count"] == 2
    # 改到正确的 S2 签票成功
    r = c.post("/api/station/reservations/R1/ticket",
               headers=station("S2"), json={})
    assert r.status_code == 201, r.text
    assert set(r.json()["box_codes"]) == {"B3", "B4"}


def test_issue_at_disallowed_station_forbidden(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    make_reservation(c, "R1", count=1, stations=("S1",))
    r = c.post("/api/station/reservations/R1/ticket",
               headers=station("S2"), json={})
    assert r.status_code == 403


# ---------------- 交付 ----------------

def _ticket_one(c, no="R1", st_code="S1", boxes=("B1",)):
    r = c.post(f"/api/station/reservations/{no}/ticket",
               headers=station(st_code), json={"box_codes": list(boxes)})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_delivery_requires_full_scan_at_issue_station(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S1")
    make_reservation(c, "R1", count=2, stations=("S1",))
    tid = _ticket_one(c, boxes=("B1", "B2"))

    # 错站
    r = c.post(f"/api/station/tickets/{tid}/deliver",
               headers=station("S2"),
               json={"box_codes": ["B1", "B2"]})
    assert r.status_code == 403
    # 少扫
    r = c.post(f"/api/station/tickets/{tid}/deliver",
               headers=station("S1"), json={"scans": [{"box_code": "B1"}]})
    assert r.status_code == 400
    # 扫错（票外箱）
    seed_box(c, "B9", "S1")
    r = c.post(f"/api/station/tickets/{tid}/deliver",
               headers=station("S1"),
               json={"box_codes": ["B1", "B9"]})
    assert r.status_code == 400
    # 全部未出库：仍 LOCKED
    av = c.get("/api/station/availability",
               headers=station("S1")).json()
    assert av["locked_count"] == 2
    assert "B9" in av["boxes"] and "B1" not in av["boxes"]

    # 整组正确 -> 交付
    r = c.post(f"/api/station/tickets/{tid}/deliver",
               headers=station("S1"),
               json={"scans": [{"box_code": "B1"}, {"box_code": "B2"}]})
    assert r.status_code == 201, r.text
    # 重复交付拒绝
    assert c.post(f"/api/station/tickets/{tid}/deliver",
                  headers=station("S1"),
                  json={"box_codes": ["B1", "B2"]}).status_code == 409
    box = next(b for b in c.get("/api/dispatch/boxes",
                                headers=DISPATCH).json() if b["code"] == "B1")
    assert box["state"] == "LENT" and box["station_code"] is None


# ---------------- 分批收回 / 防重 / 重新借出陷阱 ----------------

def test_partial_return_any_station_and_relend_trap(client):
    c, _ = client
    setup_two_stations(client)
    for b in ("B1", "B2"):
        seed_box(c, b, "S1")
    make_reservation(c, "R1", count=2, stations=("S1",))
    tid = _ticket_one(c, boxes=("B1", "B2"))
    c.post(f"/api/station/tickets/{tid}/deliver",
           headers=station("S1"), json={"box_codes": ["B1", "B2"]})

    # B1 在 S2 收回（任一站），实收才入 S2 库存
    r = c.post(f"/api/station/tickets/{tid}/return",
               headers=station("S2"), json={"box_codes": ["B1"]})
    assert r.status_code == 201, r.text
    assert r.json()["fully_returned"] is False
    assert c.get("/api/station/availability",
                 headers=station("S2")).json()["boxes"] == ["B1"]

    # 重复提交 B1：409，不二次入库
    r = c.post(f"/api/station/tickets/{tid}/return",
               headers=station("S2"), json={"box_codes": ["B1"]})
    assert r.status_code == 409
    assert c.get("/api/station/availability",
                 headers=station("S2")).json()["available_count"] == 1

    # B1 在 S2 重新被预约/签票/交付（日后重新借出）
    make_reservation(c, "R2", count=1, stations=("S2",))
    t2 = _ticket_one(c, no="R2", st_code="S2", boxes=("B1",))
    assert c.post(f"/api/station/tickets/{t2}/deliver",
                  headers=station("S2"),
                  json={"box_codes": ["B1"]}).status_code == 201

    # 旧 T1 重扫 [B1,B2]：B1 已还过 -> 409 整笔拒绝，B2 也未在本笔入库
    r = c.post(f"/api/station/tickets/{tid}/return",
               headers=station("S2"), json={"box_codes": ["B1", "B2"]})
    assert r.status_code == 409
    b1 = next(b for b in c.get("/api/dispatch/boxes",
                               headers=DISPATCH).json() if b["code"] == "B1")
    assert b1["state"] == "LENT"  # 没被旧票抢回
    s1 = c.get("/api/station/availability",
               headers=station("S1")).json()["available_count"]
    assert s1 == 0  # B2 本笔被回滚，仍在外

    # 用旧票只还真正未还的 B2（可在 S3），票结清
    r = c.post(f"/api/station/tickets/{tid}/return",
               headers=station("S3"), json={"box_codes": ["B2"]})
    assert r.status_code == 201
    assert r.json()["fully_returned"] is True
    assert r.json()["ticket_status"] == "RETURNED"
    assert "B2" in c.get("/api/station/availability",
                         headers=station("S3")).json()["boxes"]
    # 结清后再还 -> 409
    assert c.post(f"/api/station/tickets/{tid}/return",
                  headers=station("S3"),
                  json={"box_codes": ["B2"]}).status_code == 409


def test_return_idempotency_key_replay(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    make_reservation(c, "R1", count=1, stations=("S1",))
    tid = _ticket_one(c)
    c.post(f"/api/station/tickets/{tid}/deliver",
           headers=station("S1"), json={"box_codes": ["B1"]})
    h = {**station("S1"), "Idempotency-Key": "ret-key-1"}
    url = f"/api/station/tickets/{tid}/return"
    r1 = c.post(url, headers=h, json={"box_codes": ["B1"]})
    r2 = c.post(url, headers=h, json={"box_codes": ["B1"]})
    assert r1.status_code == r2.status_code == 201
    assert r1.json()["returned"] == r2.json()["returned"]
    assert c.get("/api/station/availability",
                 headers=station("S1")).json()["available_count"] == 1


# ---------------- 取消 / 过期 ----------------

def test_cancel_releases_lock_and_delivered_cannot_cancel(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    make_reservation(c, "R1", count=1, stations=("S1",))
    tid = _ticket_one(c)
    assert c.get("/api/station/availability",
                 headers=station("S1")).json()["locked_count"] == 1

    r = c.post("/api/dispatch/cancel-reservation", headers=DISPATCH,
               json={"reservation_no": "R1", "reason": "客户放弃"})
    assert r.status_code == 200, r.text
    av = c.get("/api/station/availability",
               headers=station("S1")).json()
    assert av["available_count"] == 1 and av["locked_count"] == 0
    # 重复取消 409
    assert c.post("/api/dispatch/reservations/R1/cancel",
                  headers=DISPATCH).status_code == 409
    # 票已取消，不能交付
    assert c.post(f"/api/station/tickets/{tid}/deliver",
                  headers=station("S1"),
                  json={"box_codes": ["B1"]}).status_code == 409


def test_expiry_releases_lock_but_delivered_immune(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S1")
    # R1 很快过期并签票锁 B1
    r = make_reservation(c, "R1", count=1, stations=("S1",),
                         deadline=(datetime.now(timezone.utc)
                                  + timedelta(seconds=1)).isoformat())
    _ticket_one(c, boxes=("B1",))
    # R2 正常并已交付 B2
    make_reservation(c, "R2", count=1, stations=("S1",))
    t2 = _ticket_one(c, no="R2", boxes=("B2",))
    c.post(f"/api/station/tickets/{t2}/deliver",
           headers=station("S1"), json={"box_codes": ["B2"]})

    time.sleep(1.2)
    # 清扫（显式端点）
    r = c.post("/api/dispatch/expire-overdue", headers=DISPATCH)
    assert r.status_code == 200
    assert r.json()["count"] >= 1
    av = c.get("/api/station/availability",
               headers=station("S1")).json()
    assert "B1" in av["boxes"] and av["locked_count"] == 0
    # R1 EXPIRED，其票不能再交付
    d1 = c.get("/api/dispatch/reservations/R1", headers=DISPATCH).json()
    assert d1["status"] == "EXPIRED"
    # 已交付的 R2 不受期限影响：仍可按原票还 B2
    r = c.post(f"/api/station/tickets/{t2}/return",
               headers=station("S1"), json={"box_codes": ["B2"]})
    assert r.status_code == 201, r.text


# ---------------- 普通发运闸门 / 最大可发运量 / 误拒防护 ----------------

def test_shipping_gate_and_no_false_reject_from_tentative_set(client):
    c, _ = client
    setup_two_stations(client)
    for b in ("B1", "B2", "B3"):
        seed_box(c, b, "S1")
    for b in ("B4", "B5"):
        seed_box(c, b, "S2")
    # R1 2 箱允许 S1/S2
    make_reservation(c, "R1", count=2, stations=("S1", "S2"))

    av1 = c.get("/api/station/availability",
                headers=station("S1")).json()
    assert av1["available_count"] == 3
    assert av1["max_shippable_count"] == 3  # R1 可整体挪到 S2
    av2 = c.get("/api/station/availability",
                headers=station("S2")).json()
    assert av2["max_shippable_count"] == 2  # R1 可整体挪到 S1

    # 即使选中 S1 全部三只箱（任何“临时分配给 R1 的一组箱”都包含其中），
    # 只要移出后 R1 仍可在 S2 兑现，就必须允许，不得误拒
    r = ship(c, ["B1", "B2", "B3"])
    assert r.status_code == 201, r.text


def test_shipping_blocked_when_it_breaks_forced_reservation(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S1")
    make_reservation(c, "R1", count=2, stations=("S1",))
    av = c.get("/api/station/availability",
               headers=station("S1")).json()
    assert av["max_shippable_count"] == 0
    r = ship(c, ["B1"])
    assert r.status_code == 409
    # 失败不留半笔：没有生成箱单，B1 仍在 S1 可用
    assert c.get("/api/station/availability",
                 headers=station("S1")).json()["available_count"] == 2


def test_shipping_cannot_touch_ticket_locked_box(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S1")
    make_reservation(c, "R1", count=1, stations=("S1",))
    _ticket_one(c, boxes=("B1",))
    # 已签票箱不能发运（状态已非 AVAILABLE）
    r = ship(c, ["B1"])
    assert r.status_code == 409
    # 未锁定的 B2 可以发运（无未签票需求）
    assert ship(c, ["B2"]).status_code == 201


# ---------------- 可见性 ----------------

def test_station_does_not_see_other_station_only_reservation(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    make_reservation(c, "R1", count=1, stations=("S1",))
    assert c.get("/api/station/reservations",
                 headers=station("S2")).json() == []
    assert c.get("/api/station/reservations/R1",
                 headers=station("S2")).status_code == 403
    # S1 能看到
    assert len(c.get("/api/station/reservations",
                     headers=station("S1")).json()) == 1


# ---------------- 竞争 ----------------

def test_race_two_reservations_over_single_box(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    results = []
    barrier = threading.Barrier(2)

    def fire(no):
        barrier.wait()
        r = c.post("/api/dispatch/reservations", headers=DISPATCH, json={
            "reservation_no": no, "customer_code": "C", "box_count": 1,
            "allowed_stations": ["S1"], "latest_pickup_at": future_dt()})
        results.append(r.status_code)

    ts = [threading.Thread(target=fire, args=(n,)) for n in ("RA", "RB")]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(results) == [201, 409], results
    av = c.get("/api/station/availability",
               headers=station("S1")).json()
    assert av["available_count"] == 1 and av["max_shippable_count"] == 0


def test_capacity_numbers_split_available_vs_shippable(client):
    c, _ = client
    setup_two_stations(client)
    for i in range(5):
        seed_box(c, f"B{i}", "S1")
    # 未签票预约 2 箱只允许 S1：在库可用 5，但一次普通发运最多 3
    make_reservation(c, "R1", count=2, stations=("S1",))
    av = c.get("/api/station/availability",
               headers=station("S1")).json()
    assert av["available_count"] == 5
    assert av["max_shippable_count"] == 3
    # 发运 3 箱允许
    assert ship(c, ["B0", "B1", "B2"]).status_code == 201
    # 再发运第 4 只将使预约无法兑现 -> 409
    assert ship(c, ["B3"]).status_code == 409


def test_race_create_reservation_vs_ship_box(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    results = []
    barrier = threading.Barrier(2)

    def create_r():
        barrier.wait()
        r = c.post("/api/dispatch/reservations", headers=DISPATCH, json={
            "reservation_no": "RX", "customer_code": "C", "box_count": 1,
            "allowed_stations": ["S1"], "latest_pickup_at": future_dt()})
        results.append(("create", r.status_code))

    def do_ship():
        barrier.wait()
        r = ship(c, ["B1"])
        results.append(("ship", r.status_code))

    t1, t2 = threading.Thread(target=create_r), threading.Thread(target=do_ship)
    t1.start(); t2.start(); t1.join(); t2.join()
    codes = dict(results)
    # 恰好一方成功：预约先则发运被容量闸门拒；发运先则预约因无在站箱被拒
    assert sorted(codes.values()) == [201, 409], results
    box = next(b for b in c.get("/api/dispatch/boxes",
                                headers=DISPATCH).json() if b["code"] == "B1")
    av = c.get("/api/station/availability",
               headers=station("S1")).json()
    if box["state"] == "AVAILABLE":
        # 预约赢：存在一个有效预约且箱仍在站，发运失败无箱单副作用
        assert av["available_count"] == 1
        assert av["max_shippable_count"] == 0
    else:
        # 发运赢：箱在途，预约未创建
        assert box["state"] == "IN_TRANSIT"
        assert c.get("/api/dispatch/reservations",
                     headers=DISPATCH).json() == []


def test_race_double_ticket_same_reservation(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    make_reservation(c, "R1", count=1, stations=("S1",))
    results = []
    barrier = threading.Barrier(2)

    def fire():
        barrier.wait()
        r = c.post("/api/station/reservations/R1/ticket",
                   headers=station("S1"), json={"box_codes": ["B1"]})
        results.append(r.status_code)

    ts = [threading.Thread(target=fire) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(results) == [201, 409], results
    av = c.get("/api/station/availability",
               headers=station("S1")).json()
    assert av["locked_count"] == 1 and av["available_count"] == 0


def test_race_deliver_vs_cancel(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    make_reservation(c, "R1", count=1, stations=("S1",))
    tid = _ticket_one(c)
    results = []
    barrier = threading.Barrier(2)

    def deliver():
        barrier.wait()
        r = c.post(f"/api/station/tickets/{tid}/deliver",
                   headers=station("S1"), json={"box_codes": ["B1"]})
        results.append(("deliver", r.status_code))

    def cancel():
        barrier.wait()
        r = c.post("/api/dispatch/reservations/R1/cancel",
                   headers=DISPATCH, json={"reason": "race"})
        results.append(("cancel", r.status_code))

    t1, t2 = threading.Thread(target=deliver), threading.Thread(target=cancel)
    t1.start(); t2.start(); t1.join(); t2.join()
    codes = dict(results)
    assert 409 in codes.values()
    assert any(v == 201 for k, v in codes.items() if k == "deliver") \
        or codes["cancel"] == 200
    box = next(b for b in c.get("/api/dispatch/boxes",
                                headers=DISPATCH).json() if b["code"] == "B1")
    # 箱要么 LENT（交付赢），要么 AVAILABLE（取消释放），绝不悬在中间
    assert box["state"] in ("LENT", "AVAILABLE")
    assert box["station_code"] == (None if box["state"] == "LENT" else "S1")


def test_race_double_return_adds_stock_once(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    make_reservation(c, "R1", count=1, stations=("S1",))
    tid = _ticket_one(c)
    c.post(f"/api/station/tickets/{tid}/deliver",
           headers=station("S1"), json={"box_codes": ["B1"]})
    results = []
    barrier = threading.Barrier(2)

    def fire():
        barrier.wait()
        r = c.post(f"/api/station/tickets/{tid}/return",
                   headers=station("S1"), json={"box_codes": ["B1"]})
        results.append(r.status_code)

    ts = [threading.Thread(target=fire) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(results) == [201, 409], results
    assert c.get("/api/station/availability",
                 headers=station("S1")).json()["available_count"] == 1


# ---------------- 重启持久化 ----------------

def test_reservation_ticket_and_loan_survive_restart(client):
    c, db_file = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S1")
    make_reservation(c, "R1", count=2, stations=("S1", "S2"))
    tid = _ticket_one(c, boxes=("B1", "B2"))
    c.post(f"/api/station/tickets/{tid}/deliver",
           headers=station("S1"), json={"box_codes": ["B1", "B2"]})
    c.post(f"/api/station/tickets/{tid}/return",
           headers=station("S2"), json={"box_codes": ["B1"]})

    app2 = create_app(db_file)
    with TestClient(app2) as c2:
        d = c2.get("/api/dispatch/reservations/R1",
                   headers=DISPATCH).json()
        assert d["status"] == "DELIVERED"
        t = c2.get(f"/api/station/tickets/{tid}",
                   headers=station("S2")).json()
        assert t["returned_count"] == 1
        assert t["outstanding_boxes"] == ["B2"]
        # 重启后旧票重复还 B1 仍被拒
        assert c2.post(f"/api/station/tickets/{tid}/return",
                       headers=station("S2"),
                       json={"box_codes": ["B1"]}).status_code == 409
        # 继续还 B2 成功并入 S2
        r = c2.post(f"/api/station/tickets/{tid}/return",
                    headers=station("S2"), json={"box_codes": ["B2"]})
        assert r.status_code == 201
        assert r.json()["fully_returned"] is True


# ---------------- 旧库迁移 ----------------

def test_legacy_database_migrates_and_keeps_data(tmp_path):
    db_file = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(db_file)
    # 完整复刻旧版本 schema（旧 boxes CHECK、旧 correction_events 无借箱列）
    conn.executescript(
        """
        CREATE TABLE stations (
            code TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE boxes (
            code TEXT PRIMARY KEY,
            state TEXT NOT NULL CHECK (state IN
                 ('AVAILABLE','IN_TRANSIT','MISSING','RETURNING')),
            station_code TEXT REFERENCES stations(code),
            created_at TEXT NOT NULL
        );
        CREATE TABLE manifests (
            id TEXT PRIMARY KEY, from_station TEXT, to_station TEXT,
            status TEXT, created_at TEXT, opened_at TEXT
        );
        CREATE TABLE correction_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL, box_code TEXT, manifest_id TEXT,
            station_code TEXT, actor TEXT NOT NULL, reason TEXT,
            detail TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE idempotent_requests (
            key TEXT PRIMARY KEY, response_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        INSERT INTO stations VALUES ('S1','一站','2026-01-01T00:00:00+00:00');
        INSERT INTO stations VALUES ('S2','二站','2026-01-01T00:00:00+00:00');
        INSERT INTO boxes VALUES ('B0','AVAILABLE','S1','2026-01-01T00:00:00+00:00');
        INSERT INTO boxes VALUES ('B7','IN_TRANSIT',NULL,'2026-01-02T00:00:00+00:00');
        INSERT INTO correction_events
          (event_type, actor, detail, created_at)
        VALUES ('STATION_CREATED','dispatch:S1','old event','2026-01-01T00:00:00+00:00');
        """
    )
    conn.commit()
    conn.close()

    # 用新代码打开旧库：迁移必须成功（含引用新列的索引创建）
    app = create_app(db_file)
    with TestClient(app) as c:
        av = c.get("/api/station/availability",
                   headers=station("S1")).json()
        assert av["boxes"] == ["B0"]
        # 旧事件仍在，且新字段可选
        ev = c.get("/api/dispatch/events", headers=DISPATCH).json()
        assert any(e["event_type"] == "STATION_CREATED" for e in ev)
        # 旧在途箱保持在途、不被当成可用
        boxes = {b["code"]: b["state"]
                 for b in c.get("/api/dispatch/boxes",
                                headers=DISPATCH).json()}
        assert boxes == {"B0": "AVAILABLE", "B7": "IN_TRANSIT"}
        # 新状态 CHECK 已生效：可以签票锁定
        r = c.post("/api/dispatch/reservations", headers=DISPATCH, json={
            "reservation_no": "R1", "customer_code": "C", "box_count": 1,
            "allowed_stations": ["S1"], "latest_pickup_at": future_dt()})
        assert r.status_code == 201, r.text
        r = c.post("/api/station/reservations/R1/ticket",
                   headers=station("S1"), json={"box_codes": ["B0"]})
        assert r.status_code == 201, r.text
        assert c.get("/api/station/availability",
                     headers=station("S1")).json()["locked_count"] == 1

    # 再次打开（迁移已应用）必须幂等无错
    app2 = create_app(db_file)
    with TestClient(app2) as c2:
        assert c2.get("/health").status_code == 200
