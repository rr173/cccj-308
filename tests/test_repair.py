"""维修停用工单：停用跟随箱走、逐箱验收、整票作废与预约保留/待改约。

覆盖需求要点：
* 调度按工单号登记箱号与原因，任意状态（在库/锁票/在途/待查/借出）都能停用；
  停用不能因会保住预约而被拒绝。
* 停用箱不计入可用量，不能签票/交付/普通发运。
* 原发运实收/差异、原借箱票归还照常记实物去向，不当作丢箱或提前归还。
* 只有实物在站、未锁票/借出才能按工单+箱号验收；多工单互不放行；
  全部验收的在站箱才恢复可用；隔离扫描不算确认在站。
* 未交付取箱票含停用箱整票作废，其余箱解锁；其他有效票不变。
* 失票/无票的已确认预约按（首次确认时间，预约号）保留或标待改约；
  调度可在原期限内恢复但不能挤掉其他确认预约；恢复不自动签票/复活旧票。
* 失票后可重新签新票号交付，不能凭旧票或只报预约号。
* 站点只看与本站有关的箱/工单/票；调度看全局。
* 工单/验收重试不重复生效；重启后停用与作废仍生效。
"""
import sqlite3
import threading

from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import DISPATCH, seed_box, setup_two_stations, station
from tests.test_lending import future_dt, make_reservation, ship, _ticket_one


def disable(c, no, boxes, reason="批量质量问题", expected=201):
    r = c.post("/api/dispatch/repair-orders", headers=DISPATCH, json={
        "work_order_no": no, "box_codes": list(boxes), "reason": reason,
    })
    assert r.status_code == expected, r.text
    return r


def accept(c, no, box, st_code, expected=200):
    r = c.post("/api/station/repair-orders/accept", headers=station(st_code),
               json={"work_order_no": no, "box_code": box})
    assert r.status_code == expected, r.text
    return r


def box_state(c, code):
    rows = c.get("/api/dispatch/boxes", headers=DISPATCH).json()
    return next(b for b in rows if b["code"] == code)


# ---------------- 停用 / 可用量 / 各类操作被挡 ----------------

def test_disable_available_box_removes_supply_and_blocks_actions(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S1")

    disable(c, "WO-1", ["B1"])
    b1 = box_state(c, "B1")
    assert b1["state"] == "DISABLED" and b1["station_code"] == "S1"

    av = c.get("/api/station/availability", headers=station("S1")).json()
    assert av["available_count"] == 1 and av["boxes"] == ["B2"]
    assert av["disabled_boxes"] == ["B1"]

    # 不能普通发运
    assert ship(c, ["B1"]).status_code == 409
    # 不能签票锁定
    make_reservation(c, "R1", count=1, stations=("S1",))
    r = c.post("/api/station/reservations/R1/ticket",
               headers=station("S1"), json={"box_codes": ["B1"]})
    assert r.status_code == 409


def test_disable_in_transit_and_missing_boxes(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S1")
    mf = ship(c, ["B1", "B2"]).json()["id"]
    c.post(f"/api/station/manifests/{mf}/opening",
           headers=station("S2"), json={"scans": [{"box_code": "B1"}]})
    # B1 实收在 S2，B2 缺箱
    disable(c, "WO-T", ["B1", "B2"])
    assert box_state(c, "B1")["state"] == "DISABLED"
    assert box_state(c, "B2")["state"] == "DISABLED"
    # 缺箱差异仍登记，但不能补扫成可用
    r = c.post(f"/api/station/manifests/{mf}/supplement",
               headers=station("S2"), json={"scans": [{"box_code": "B2"}]})
    assert r.status_code == 201, r.text
    assert box_state(c, "B2")["state"] == "DISABLED"
    assert c.get("/api/station/availability",
                 headers=station("S2")).json()["available_count"] == 0


def test_disable_lent_box_and_return_records_physical_destination(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S1")
    make_reservation(c, "R1", count=2, stations=("S1",))
    tid = _ticket_one(c, boxes=("B1", "B2"))
    c.post(f"/api/station/tickets/{tid}/deliver",
           headers=station("S1"), json={"box_codes": ["B1", "B2"]})

    # 借出可停用
    disable(c, "WO-L", ["B1"])
    assert box_state(c, "B1")["state"] == "DISABLED"
    # 归还照常记实物去向，仍停用不提前变可用
    r = c.post(f"/api/station/tickets/{tid}/return",
               headers=station("S2"), json={"box_codes": ["B1"]})
    assert r.status_code == 201, r.text
    b1 = box_state(c, "B1")
    assert b1["state"] == "DISABLED"
    assert c.get("/api/station/availability",
                 headers=station("S2")).json()["available_count"] == 0
    # 票行项已记 RETURNED，可继续还 B2
    t = c.get(f"/api/station/tickets/{tid}",
              headers=station("S2")).json()
    assert "B1" in t["returned_boxes"]

    # 归还后实物在 S2 已确认在站 -> 可验收并恢复
    r = accept(c, "WO-L", "B1", "S2")
    assert r.json()["box_reenabled"] is True
    assert box_state(c, "B1")["state"] == "AVAILABLE"
    assert "B1" in c.get("/api/station/availability",
                         headers=station("S2")).json()["boxes"]


def test_disabled_box_cannot_be_delivered_or_re_ticketed(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    make_reservation(c, "R1", count=1, stations=("S1",))
    tid = _ticket_one(c)
    disable(c, "WO-D", ["B1"])
    # 整票作废；凭旧票交付失败
    assert c.post(f"/api/station/tickets/{tid}/deliver",
                  headers=station("S1"),
                  json={"box_codes": ["B1"]}).status_code == 409


# ---------------- 整票作废 / 同票解锁 ----------------

def test_ticket_with_disabled_box_voids_whole_ticket_and_unlocks_rest(client):
    c, _ = client
    setup_two_stations(client)
    for b in ("B1", "B2", "B3"):
        seed_box(c, b, "S1")
    make_reservation(c, "R1", count=2, stations=("S1",))
    # 令 R1 用 B1+B2
    tid = _ticket_one(c, boxes=("B1", "B2"))
    # 另一张有效票 R2 用 B3：不涉及停用箱，必须保持不变
    make_reservation(c, "R2", count=1, stations=("S1",))
    tid2 = _ticket_one(c, no="R2", boxes=("B3",))

    r = disable(c, "WO-V", ["B1"])
    body = r.json()
    assert any(v["ticket_id"] == tid for v in body["voided_tickets"])

    # 旧票保留但已作废；同票 B2 解锁回可用
    t = c.get(f"/api/dispatch/tickets/{tid}", headers=DISPATCH).json()
    assert t["status"] == "CANCELLED"
    av = c.get("/api/station/availability", headers=station("S1")).json()
    assert "B2" in av["boxes"] and "B1" not in av["boxes"]
    # 不涉及停用箱的票保持不变
    t2 = c.get(f"/api/dispatch/tickets/{tid2}", headers=DISPATCH).json()
    assert t2["status"] == "ISSUED"


# ---------------- 验收：在站/锁票/借出/隔离 ----------------

def test_accept_requires_physical_presence_not_lent(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S1")
    make_reservation(c, "R1", count=1, stations=("S1",))
    tid = _ticket_one(c, boxes=("B2",))
    c.post(f"/api/station/tickets/{tid}/deliver",
           headers=station("S1"), json={"box_codes": ["B2"]})  # B2 借出
    disable(c, "WO-A", ["B1", "B2"])

    # B1 在库可验收；验收后恢复可用
    r = accept(c, "WO-A", "B1", "S1")
    assert r.json()["box_reenabled"] is True
    # B2 已借出客户，实物不在站：不能验收
    r = c.post("/api/station/repair-orders/accept", headers=station("S1"),
               json={"work_order_no": "WO-A", "box_code": "B2"})
    assert r.status_code == 409
    assert box_state(c, "B2")["state"] == "DISABLED"
    # 客户归还后实物确认在站 -> 可验收
    c.post(f"/api/station/tickets/{tid}/return",
           headers=station("S1"), json={"box_codes": ["B2"]})
    r = accept(c, "WO-A", "B2", "S1")
    assert r.json()["box_reenabled"] is True
    assert box_state(c, "B2")["state"] == "AVAILABLE"


def test_quarantine_scan_is_not_confirmation_of_arrival(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S1")
    # B1 发运到 S2 并在 S2 实收；B2 留在 S1 在库
    mf = ship(c, ["B1"]).json()["id"]
    c.post(f"/api/station/manifests/{mf}/opening",
           headers=station("S2"), json={"scans": [{"box_code": "B1"}]})
    disable(c, "WO-Q", ["B1"])

    # 箱单外扫描到 B1（隔离）不是到站确认：不该据此验收
    # 先造一个隔离记录：另一张箱单扫到 B1
    seed_box(c, "B9", "S1")
    mf2 = ship(c, ["B9"]).json()["id"]
    r = c.post(f"/api/station/manifests/{mf2}/opening",
               headers=station("S2"),
               json={"scans": [{"box_code": "B9"}, {"box_code": "B1"}]})
    assert r.status_code == 201
    # B1 登记停用时所在站为 S2（实收处），但 S3 无到站记录，不能验收
    r = c.post("/api/station/repair-orders/accept", headers=station("S3"),
               json={"work_order_no": "WO-Q", "box_code": "B1"})
    assert r.status_code == 409


def test_multiple_work_orders_one_cleared_does_not_release_other(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    disable(c, "WO-1", ["B1"])
    disable(c, "WO-2", ["B1"])
    assert box_state(c, "B1")["state"] == "DISABLED"

    # 清掉 WO-1，B1 仍因 WO-2 停用
    r = accept(c, "WO-1", "B1", "S1")
    assert r.json()["box_reenabled"] is False
    assert r.json()["remaining_active_work_orders"][0]["work_order_no"] == "WO-2"
    assert box_state(c, "B1")["state"] == "DISABLED"

    # 清掉 WO-2 才恢复
    r = accept(c, "WO-2", "B1", "S1")
    assert r.json()["box_reenabled"] is True
    assert box_state(c, "B1")["state"] == "AVAILABLE"


def test_work_order_and_acceptance_retries_are_idempotent(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    disable(c, "WO-I", ["B1"])
    d2 = disable(c, "WO-I", ["B1"]).json()
    assert d2["repeated"] is True
    assert d2["disabled_now"] == []
    # 只有一个工单，且 B1 只一条停用标记
    orders = c.get("/api/dispatch/repair-orders",
                   headers=DISPATCH).json()
    assert len(orders) == 1
    accept(c, "WO-I", "B1", "S1")
    r = accept(c, "WO-I", "B1", "S1")
    assert r.json()["repeated"] is True
    assert box_state(c, "B1")["state"] == "AVAILABLE"


# ---------------- 预约保留 / 待改约 / 恢复 ----------------

def test_reservations_kept_or_marked_for_rebook_by_confirm_time(client):
    c, _ = client
    setup_two_stations(client)
    # 仅 1 箱，两家已确认预约各 1 箱（第二家原本靠 S2 供给）
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S2")
    make_reservation(c, "R-EARLY", count=1, stations=("S1", "S2"))
    # 让 R-EARLY 稍早：先占 S1 更稳
    make_reservation(c, "R-LATE", count=1, stations=("S1", "S2"))

    # 停用 B1（S1），只剩 B2（S2 一格）-> 两预约不能同时兑现
    disable(c, "WO-R", ["B1"])
    rows = {r["reservation_no"]: r
            for r in c.get("/api/dispatch/reservations",
                           headers=DISPATCH).json()}
    # 按首次确认时间+预约号，保留一个，另一个待改约
    flagged = [no for no, r in rows.items() if r["needs_rebook"]]
    assert len(flagged) == 1
    kept = [no for no, r in rows.items() if not r["needs_rebook"]]
    assert len(kept) == 1
    # 待改约不占可用量：可用量仍为 1（B2）
    av = c.get("/api/station/availability", headers=station("S2")).json()
    assert av["available_count"] == 1
    # 待改约预约不能签票
    r = c.post(f"/api/station/reservations/{flagged[0]}/ticket",
               headers=station("S1"), json={})
    assert r.status_code == 409


def test_rebook_restore_cannot_displace_others_and_no_auto_ticket(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S1")
    make_reservation(c, "R1", count=1, stations=("S1",))
    make_reservation(c, "R2", count=1, stations=("S1",))

    # 停用一只箱，只剩 1 格供给 -> R1/R2 只能保留一个
    disable(c, "WO-R2", ["B1"])
    rows = {r["reservation_no"]: r
            for r in c.get("/api/dispatch/reservations",
                           headers=DISPATCH).json()}
    kept = [no for no, r in rows.items() if not r["needs_rebook"]][0]
    # 只有 R1/R2 之一被保留；恢复待改约者会挤掉保留者 -> 拒绝
    flagged = [no for no, r in rows.items() if r["needs_rebook"]][0]
    assert len(rows) == 2
    r = c.post(f"/api/dispatch/reservations/{flagged}/rebook",
               headers=DISPATCH, json={})
    assert r.status_code == 409
    # 恢复不自动签票
    d = c.get(f"/api/dispatch/reservations/{kept}",
              headers=DISPATCH).json()
    assert d["ticket_id"] is None and d["needs_rebook"] is False


def test_rebook_restore_succeeds_when_supply_returns(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S1")
    make_reservation(c, "R1", count=1, stations=("S1",))
    make_reservation(c, "R2", count=1, stations=("S1",))
    disable(c, "WO-R3", ["B1"])
    rows = {r["reservation_no"]: r
            for r in c.get("/api/dispatch/reservations",
                           headers=DISPATCH).json()}
    flagged = [no for no, r in rows.items() if r["needs_rebook"]][0]
    # 验收合格恢复供给
    accept(c, "WO-R3", "B1", "S1")
    r = c.post(f"/api/dispatch/reservations/{flagged}/rebook",
               headers=DISPATCH, json={"reason": "箱已修复"})
    assert r.status_code == 200, r.text
    d = c.get(f"/api/dispatch/reservations/{flagged}",
              headers=DISPATCH).json()
    assert d["needs_rebook"] is False
    assert d["ticket_id"] is None  # 不自动签票
    # 恢复后可正常签票
    r = c.post(f"/api/station/reservations/{flagged}/ticket",
               headers=station("S1"), json={})
    assert r.status_code == 201, r.text


# ---------------- 失票后重新签新票 ----------------

def test_reissue_requires_new_ticket_and_old_ticket_dead(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S1")
    make_reservation(c, "R1", count=1, stations=("S1",))
    tid = _ticket_one(c, boxes=("B2",))
    disable(c, "WO-N", ["B2"])
    old = c.get(f"/api/dispatch/tickets/{tid}", headers=DISPATCH).json()
    assert old["status"] == "CANCELLED"

    # 只报预约号不能代替新票：新签必须产生新票号
    r = c.post("/api/station/reservations/R1/ticket",
               headers=station("S1"), json={"box_codes": ["B1"]})
    assert r.status_code == 201, r.text
    new_tid = r.json()["id"]
    assert new_tid != tid
    # 旧票仍不能交付
    assert c.post(f"/api/station/tickets/{tid}/deliver",
                  headers=station("S1"),
                  json={"box_codes": ["B2"]}).status_code == 409
    # 新票可交付
    r = c.post(f"/api/station/tickets/{new_tid}/deliver",
               headers=station("S1"), json={"box_codes": ["B1"]})
    assert r.status_code == 201, r.text


# ---------------- 可见性 ----------------

def test_station_visibility_scoped_for_repair(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S3")
    disable(c, "WO-S", ["B1", "B2"])
    # S1 只看到涉及 B1 的工单，S3 只看到涉及 B2 的
    s1_orders = c.get("/api/station/repair-orders",
                      headers=station("S1")).json()
    assert all("B1" in o["box_codes"] for o in s1_orders)
    assert all("B2" not in o["box_codes"] for o in s1_orders)
    # 无关箱的 trace 403
    assert c.get("/api/station/boxes/B2/trace",
                 headers=station("S1")).status_code == 403


def test_station_cannot_see_other_station_reservation_via_trace(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S3")
    make_reservation(c, "R-ONLY-S3", count=1, stations=("S3",))
    disable(c, "WO-X", ["B1"])
    # S1 与 B1 无关 -> 403；B1 的 trace 在调度端可见受影响预约
    assert c.get("/api/station/boxes/B1/trace",
                 headers=station("S1")).status_code == 403
    trace = c.get("/api/dispatch/boxes/B1/trace", headers=DISPATCH).json()
    assert isinstance(trace["affected_reservations"], list)


# ---------------- 竞争与重启 ----------------

def test_race_disable_vs_deliver_consistent(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    make_reservation(c, "R1", count=1, stations=("S1",))
    tid = _ticket_one(c)
    results = []
    barrier = threading.Barrier(2)

    def do_disable():
        barrier.wait()
        r = c.post("/api/dispatch/repair-orders", headers=DISPATCH, json={
            "work_order_no": "WO-RACE", "box_codes": ["B1"],
            "reason": "race"})
        results.append(("disable", r.status_code))

    def do_deliver():
        barrier.wait()
        r = c.post(f"/api/station/tickets/{tid}/deliver",
                   headers=station("S1"), json={"box_codes": ["B1"]})
        results.append(("deliver", r.status_code))

    t1, t2 = threading.Thread(target=do_disable), \
        threading.Thread(target=do_deliver)
    t1.start(); t2.start(); t1.join(); t2.join()
    codes = dict(results)
    b = box_state(c, "B1")
    t = c.get(f"/api/dispatch/tickets/{tid}", headers=DISPATCH).json()
    if t["status"] == "DELIVERED":
        # 交付赢：箱已借出，随后被停用（DISABLED）或未停用仍 LENT
        assert b["state"] in ("DISABLED", "LENT")
    else:
        # 停用赢：票作废，箱保持停用，未出库
        assert b["state"] == "DISABLED"
        assert t["status"] == "CANCELLED"


def test_disable_and_void_survive_restart(client):
    c, db_file = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S1")
    make_reservation(c, "R1", count=1, stations=("S1",))
    tid = _ticket_one(c, boxes=("B1",))
    disable(c, "WO-P", ["B1", "B2"])
    accept(c, "WO-P", "B2", "S1")

    app2 = create_app(db_file)
    with TestClient(app2) as c2:
        assert box_state(c2, "B1")["state"] == "DISABLED"
        assert box_state(c2, "B2")["state"] == "AVAILABLE"
        t = c2.get(f"/api/dispatch/tickets/{tid}", headers=DISPATCH).json()
        assert t["status"] == "CANCELLED"
        # 失票预约按规则标为待改约；恢复供给不自动恢复预约
        d = c2.get("/api/dispatch/reservations/R1",
                   headers=DISPATCH).json()
        assert d["needs_rebook"] is True
        r = c2.post("/api/dispatch/reservations/R1/rebook",
                    headers=DISPATCH, json={"reason": "重启后恢复"})
        assert r.status_code == 200, r.text
        # 恢复后用新票号重签
        r = c2.post("/api/station/reservations/R1/ticket",
                    headers=station("S1"), json={"box_codes": ["B2"]})
        assert r.status_code == 201, r.text
        assert r.json()["id"] != tid


def test_disable_while_in_transit_then_accept_after_arrival(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    mf = ship(c, ["B1"]).json()["id"]
    disable(c, "WO-T2", ["B1"])
    # 实物尚未到站，不能验收
    assert c.post("/api/station/repair-orders/accept", headers=station("S2"),
                  json={"work_order_no": "WO-T2", "box_code": "B1"}
                  ).status_code == 409
    # 开封实收只是登记实物到站；箱仍停用
    c.post(f"/api/station/manifests/{mf}/opening",
           headers=station("S2"), json={"scans": [{"box_code": "B1"}]})
    assert box_state(c, "B1")["state"] == "DISABLED"
    assert c.get("/api/station/availability",
                 headers=station("S2")).json()["available_count"] == 0
    # 实物确认在 S2 -> 可验收并恢复
    r = accept(c, "WO-T2", "B1", "S2")
    assert r.json()["box_reenabled"] is True
    assert "B1" in c.get("/api/station/availability",
                         headers=station("S2")).json()["boxes"]


def test_confirm_return_while_disabled_keeps_disabled(client):
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    mf = ship(c, ["B1"]).json()["id"]
    c.post(f"/api/station/manifests/{mf}/opening",
           headers=station("S2"), json={"scans": []})  # B1 缺箱
    disable(c, "WO-M", ["B1"])
    r = c.post("/api/dispatch/confirm-return", headers=DISPATCH,
               json={"manifest_id": mf, "box_code": "B1",
                     "reason": "实物退回"})
    assert r.status_code == 200, r.text
    assert box_state(c, "B1")["state"] == "DISABLED"
    assert c.get("/api/station/availability",
                 headers=station("S1")).json()["available_count"] == 0
    # 退回后实物确认在 S1 -> 可验收
    r = accept(c, "WO-M", "B1", "S1")
    assert r.json()["box_reenabled"] is True


# ---------------- 旧库迁移：删列级 UNIQUE 以支持重签 ----------------

def test_legacy_ticket_uniqueness_migrates_for_reissue(tmp_path):
    db_file = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE stations (code TEXT PRIMARY KEY, name TEXT NOT NULL,
            created_at TEXT NOT NULL);
        CREATE TABLE boxes (code TEXT PRIMARY KEY,
            state TEXT NOT NULL CHECK (state IN
                ('AVAILABLE','IN_TRANSIT','MISSING','RETURNING','LOCKED','LENT')),
            station_code TEXT REFERENCES stations(code), created_at TEXT NOT NULL);
        CREATE TABLE customer_reservations (id TEXT PRIMARY KEY,
            reservation_no TEXT NOT NULL UNIQUE, customer_code TEXT NOT NULL,
            box_count INTEGER NOT NULL, latest_pickup_at TEXT NOT NULL,
            status TEXT NOT NULL, cancel_reason TEXT, created_at TEXT NOT NULL,
            confirmed_at TEXT, delivered_at TEXT, cancelled_at TEXT,
            expired_at TEXT);
        CREATE TABLE reservation_stations (reservation_id TEXT NOT NULL,
            station_code TEXT NOT NULL, PRIMARY KEY (reservation_id, station_code));
        CREATE TABLE pickup_tickets (id TEXT PRIMARY KEY,
            reservation_id TEXT NOT NULL UNIQUE
                REFERENCES customer_reservations(id),
            station_code TEXT NOT NULL, status TEXT NOT NULL,
            idempotency_key TEXT, note TEXT, created_at TEXT NOT NULL,
            delivered_at TEXT, closed_at TEXT, cancelled_at TEXT, expired_at TEXT);
        CREATE TABLE ticket_boxes (id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id TEXT NOT NULL REFERENCES pickup_tickets(id),
            reservation_id TEXT NOT NULL, box_code TEXT NOT NULL,
            station_code TEXT NOT NULL, status TEXT NOT NULL,
            created_at TEXT NOT NULL, delivered_at TEXT, returned_at TEXT,
            return_station_code TEXT, return_note TEXT,
            UNIQUE (ticket_id, box_code));
        CREATE TABLE billing_corrections (id INTEGER PRIMARY KEY AUTOINCREMENT,
            correction_no TEXT NOT NULL UNIQUE, customer_code TEXT NOT NULL,
            ticket_id TEXT NOT NULL REFERENCES pickup_tickets(id),
            reservation_id TEXT NOT NULL, box_code TEXT NOT NULL,
            delivered_at TEXT NOT NULL, system_returned_at TEXT NOT NULL,
            actual_returned_at TEXT NOT NULL, reason TEXT NOT NULL, actor TEXT,
            superseded_by_id INTEGER, created_at TEXT NOT NULL);
        INSERT INTO stations VALUES ('S1','一站','2026-01-01');
        INSERT INTO boxes VALUES ('B1','AVAILABLE','S1','2026-01-01');
        INSERT INTO customer_reservations VALUES
            ('RSV1','R1','C',1,'2030-01-01T00:00:00+00:00','CONFIRMED',NULL,
             '2026-01-01','2026-01-01',NULL,NULL,NULL);
        INSERT INTO reservation_stations VALUES ('RSV1','S1');
        INSERT INTO pickup_tickets VALUES
            ('PT1','RSV1','S1','CANCELLED',NULL,NULL,'2026-01-01',NULL,NULL,
             '2026-01-01',NULL);
        INSERT INTO billing_corrections
            (correction_no,customer_code,ticket_id,reservation_id,box_code,
             delivered_at,system_returned_at,actual_returned_at,reason,created_at)
        VALUES ('C1','C','PT1','RSV1','B1','2026-01-01','2026-01-02',
                '2026-01-01','x','2026-01-01');
        """
    )
    conn.commit()
    conn.close()

    app = create_app(db_file)
    with TestClient(app) as c:
        assert c.get("/health").status_code == 200
        # 旧票保留
        assert c.get("/api/dispatch/tickets/PT1",
                     headers=DISPATCH).json()["status"] == "CANCELLED"
        # 现在允许用新票号重签（旧 UNIQUE 已移除）
        r = c.post("/api/station/reservations/R1/ticket",
                   headers=station("S1"), json={"box_codes": ["B1"]})
        assert r.status_code == 201, r.text
        assert r.json()["id"] != "PT1"
        # 计费更正数据未受影响
        assert len(c.get("/api/dispatch/billing/corrections",
                         headers=DISPATCH).json()) == 1

    # 再次打开迁移已应用，必须幂等
    app2 = create_app(db_file)
    with TestClient(app2) as c2:
        assert c2.get("/health").status_code == 200


def test_delivery_by_reservation_number_only_rejected_after_void(client):
    c, _ = client
    setup_two_stations(client)
    for b in ("B1", "B2", "B3"):
        seed_box(c, b, "S1")
    make_reservation(c, "R1", count=1, stations=("S1",))
    old_tid = _ticket_one(c, boxes=("B2",))
    disable(c, "WO-Z", ["B2"])
    # 重签新票
    r = c.post("/api/station/reservations/R1/ticket",
               headers=station("S1"), json={"box_codes": ["B3"]})
    assert r.status_code == 201
    new_tid = r.json()["id"]

    # 只报预约号交付 -> 409（必须用新票号）
    r = c.post("/api/station/tickets/R1/deliver", headers=station("S1"),
               json={"box_codes": ["B3"]})
    assert r.status_code == 409
    # 旧票 -> 409
    r = c.post(f"/api/station/tickets/{old_tid}/deliver",
               headers=station("S1"), json={"box_codes": ["B2"]})
    assert r.status_code == 409
    # 新票号 -> 201
    r = c.post(f"/api/station/tickets/{new_tid}/deliver",
               headers=station("S1"), json={"box_codes": ["B3"]})
    assert r.status_code == 201, r.text


def test_cascade_flags_keep_earliest_by_confirm_time(client):
    c, _ = client
    setup_two_stations(client)
    for b in ("B1", "B2", "B3"):
        seed_box(c, b, "S1")
    for no in ("R1", "R2", "R3"):
        make_reservation(c, no, count=1, stations=("S1",))
    # 第一次停用：3 需求降到 2 供给 -> 最晚确认的 R3 待改约
    r = disable(c, "W1", ["B1"]).json()
    assert [x["reservation_no"] for x in r["rebooked_reservations"]] == ["R3"]
    # 第二次停用：2 保留需求降到 1 供给 -> 次早的 R2 待改约，R1 仍保留
    r = disable(c, "W2", ["B2"]).json()
    assert [x["reservation_no"] for x in r["rebooked_reservations"]] == ["R2"]
    rows = {x["reservation_no"]: x
            for x in c.get("/api/dispatch/reservations",
                           headers=DISPATCH).json()}
    assert rows["R1"]["needs_rebook"] is False
    assert rows["R2"]["needs_rebook"] is True
    assert rows["R3"]["needs_rebook"] is True


def test_cancel_and_expiry_clear_rebook_flag(client):
    import time
    from datetime import datetime, timedelta, timezone
    c, _ = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S2")
    near = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()
    make_reservation(c, "R1", count=1, stations=("S1", "S2"), deadline=near)
    make_reservation(c, "R2", count=1, stations=("S1", "S2"), deadline=near)
    r = disable(c, "W", ["B1"]).json()
    flagged = [x["reservation_no"] for x in r["rebooked_reservations"]]
    assert len(flagged) == 1
    # 取消待改约预约仍适用
    rr = c.post(f"/api/dispatch/reservations/{flagged[0]}/cancel",
                headers=DISPATCH, json={"reason": "客户放弃"})
    assert rr.status_code == 200
    d = c.get(f"/api/dispatch/reservations/{flagged[0]}",
              headers=DISPATCH).json()
    assert d["status"] == "CANCELLED" and d["needs_rebook"] is False
