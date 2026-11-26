"""周转箱占用费月结：箱日口径、免费箱日、更正重分配、历史差额、关账竞跑。

借还记录一律通过真实 HTTP 借还流程产生，只有时间戳用 SQL 回填到确定的
历史时刻（模拟真实时间流逝/晚录入），不直接伪造箱或票。
"""
import sqlite3
import threading
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import DISPATCH, seed_box, setup_two_stations, station

UTC = timezone.utc


# ---------------------------------------------------------------- 时间工具

def month_str(offset: int) -> str:
    now = datetime.now(UTC)
    year, mon = now.year, now.month + offset
    while mon <= 0:
        year, mon = year - 1, mon + 12
    while mon > 12:
        year, mon = year + 1, mon - 12
    return f"{year:04d}-{mon:02d}"


def at(month: str, day: int, hour: int = 10, minute: int = 0) -> str:
    return f"{month}-{day:02d}T{hour:02d}:{minute:02d}:00+00:00"


# ---------------------------------------------------------------- 借还脚手架

class Loan:
    """一张取箱票上的一组箱，附带可回填的交付/收回时刻。"""

    def __init__(self, client, ticket_id, boxes):
        self.client = client
        self.ticket_id = ticket_id
        self.boxes = boxes


def make_loan(c, db_file, reservation_no, customer, delivered, returned,
              boxes_times, home="S1"):
    """创建真实预约->签票->交付->（部分）收回，再把每箱时间回填。

    boxes_times: [(box_code, delivered_at, returned_at_or_None), ...]
    返回 Loan。returned_at 为 None 的箱保持 DELIVERED 未归还。
    """
    c, _ = c, db_file
    codes = [b[0] for b in boxes_times]
    r = c.post("/api/dispatch/reservations", headers=DISPATCH, json={
        "reservation_no": reservation_no,
        "customer_code": customer,
        "box_count": len(codes),
        "allowed_stations": [home],
        "latest_pickup_at": "2030-01-01T00:00:00+00:00",
    })
    assert r.status_code == 201, r.text
    t = c.post(f"/api/station/reservations/{reservation_no}/ticket",
               headers=station(home), json={"box_codes": codes})
    assert t.status_code == 201, t.text
    tid = t.json()["id"]
    d = c.post(f"/api/station/tickets/{tid}/deliver", headers=station(home),
               json={"box_codes": codes})
    assert d.status_code == 201, d.text
    to_return = [b[0] for b in boxes_times if b[2] is not None]
    if to_return:
        rr = c.post(f"/api/station/tickets/{tid}/return",
                    headers=station(home), json={"box_codes": to_return})
        assert rr.status_code == 201, rr.text

    conn = sqlite3.connect(db_file)
    try:
        for box, deliv, ret in boxes_times:
            conn.execute(
                "UPDATE ticket_boxes SET delivered_at = ?, returned_at = ?"
                " WHERE ticket_id = ? AND box_code = ?",
                (deliv, ret, tid, box),
            )
        conn.commit()
    finally:
        conn.close()
    return Loan(c, tid, codes)


def get_pending(c, customer, month=None):
    url = f"/api/dispatch/billing/pending/{customer}"
    if month:
        url += f"?service_month={month}"
    r = c.get(url, headers=DISPATCH)
    assert r.status_code == 200, r.text
    return r.json()


def close(c, customer, month, expected=200):
    r = c.post("/api/dispatch/billing/close", headers=DISPATCH, json={
        "customer_code": customer, "service_month": month})
    assert r.status_code == expected, r.text
    return r.json()


def correct(c, no, ticket_id, box_code, actual, reason="晚录入还箱",
            expected=201):
    r = c.post("/api/dispatch/billing/corrections", headers=DISPATCH, json={
        "correction_no": no, "ticket_id": ticket_id, "box_code": box_code,
        "actual_returned_at": actual, "reason": reason})
    assert r.status_code == expected, r.text
    return r.json()


def box_line(usage, box):
    return next(x for x in usage["lines"] if x["box_code"] == box)


# ================================================================== 箱日口径

def test_box_day_midnight_rule_and_partial_days(client):
    c, db_file = client
    setup_two_stations(client)
    for b in ("B1", "B2", "B3"):
        seed_box(c, b, "S1")
    m = month_str(-1)
    loan = make_loan(c, db_file, "R1", "C1", None, None, [
        # 正好 0 点还箱：不计还箱当天
        ("B1", at(m, 1), at(m, 2, 0, 0)),
        # 白天还箱：还箱当天有非零占用，计 1 天
        ("B2", at(m, 3, 8), at(m, 3, 20)),
        # 跨月未还：本月计到月末
        ("B3", at(m, 28, 23), None),
    ])
    usage = get_pending(c, "C1", m)["usage"]
    b1, b2, b3 = (box_line(usage, b) for b in ("B1", "B2", "B3"))
    # B1: m-01 到次日 0 点 -> 只看 m-01 一天
    assert b1["box_days"] == 1
    assert b1["billing_returned_at"].startswith(at(m, 2, 0, 0))
    # B2: 同一天交付与收回 -> 1 天
    assert b2["box_days"] == 1
    # B3: m-28,m-29,m-30 三天（无论大小月，月末当天也计）
    assert b3["box_days"] >= 3
    assert b3["return_source"] == "UNRETURNED"
    assert b3["billing_returned_at"] is None


# ================================================================== 免费箱日

def test_free_ten_box_days_order_by_date_ticket_box(client):
    c, db_file = client
    setup_two_stations(client)
    boxes = [f"B{i:02d}" for i in range(1, 5)]
    for b in boxes:
        seed_box(c, b, "S1")
    m = month_str(-1)
    # 两张票：T1 两箱各覆盖 m-02..m-03（4 个箱日），T2 两箱各覆盖 m-02..m-04
    # 免费顺序按（日期, 票号, 箱号）：T1 先于 T2（PT 前缀同，比较十六进制串）
    t1 = make_loan(c, db_file, "R1", "C1", None, None, [
        ("B01", at(m, 2), at(m, 3, 23)),
        ("B02", at(m, 2), at(m, 3, 23)),
    ])
    t2 = make_loan(c, db_file, "R2", "C1", None, None, [
        ("B03", at(m, 2), at(m, 4, 23)),
        ("B04", at(m, 2), at(m, 4, 23)),
    ])
    detail = get_pending(c, "C1", m)
    usage = detail["usage"]
    free_days = sum(x["free_days"] for x in usage["lines"])
    assert free_days == 10
    assert usage["totals"]["free_box_days"] == 10
    # 每个箱日单价 200 分，减免额 = 免费箱日 * 200
    assert usage["totals"]["discount_cents"] == 2000
    assert usage["free_policy"]["rate_cents_per_box_day"] == 200
    assert usage["free_policy"]["order"] == [
        "occupied_date", "ticket_id", "box_code"]
    # 明细逐箱说明减免：每箱 free_days == len(free_dates)
    for line in usage["lines"]:
        assert line["free_days"] == len(line["free_dates"])
        assert line["billable_days"] == line["box_days"] - line["free_days"]
        assert line["amount_cents"] == line["billable_days"] * 200
        assert line["discount_cents"] == line["free_days"] * 200


def test_free_days_reallocate_when_earlier_loan_shrinks(client):
    """更正让早票少占日期后，免费额度自动转给后面的票。"""
    c, db_file = client
    setup_two_stations(client)
    for b in ("B1", "B2", "B3"):
        seed_box(c, b, "S1")
    m = month_str(-1)
    # T-a 覆盖 1..8 日（8 天）；T-b 覆盖 1..8 日（8 天）；共 16 天
    ta = make_loan(c, db_file, "R1", "C1", None, None, [
        ("B1", at(m, 1), at(m, 8, 23))])
    tb = make_loan(c, db_file, "R2", "C1", None, None, [
        ("B2", at(m, 1), at(m, 8, 23))])
    # 先建的票先获得免费额度（票号升序；同前缀下随机 ID 不可控，
    # 因此按“哪些箱日落在免费集合”而非固定箱号断言）
    # 两张票各有 8 天且同日起。免费按（日期, 票号, 箱号）逐日排序，两票
    # 在每天各占一格，前 5 天共 10 个箱日免费后各得 5 天免费。
    before = get_pending(c, "C1", m)["usage"]
    assert before["totals"]["free_box_days"] == 10
    free_pair = sorted(
        (box_line(before, b)["free_days"] for b in ("B1", "B2")))
    assert free_pair == [5, 5]
    assert box_line(before, "B1")["billable_days"] == 3

    # 更正 T-a 的实际归还为 1..2 日（2 天），释放 6 个免费箱日
    correct(c, "COR1", ta.ticket_id, "B1", at(m, 2, 23))
    after = get_pending(c, "C1", m)["usage"]
    assert box_line(after, "B1")["box_days"] == 2
    assert box_line(after, "B1")["free_days"] == 2
    assert box_line(after, "B2")["free_days"] == 8
    assert box_line(after, "B2")["billable_days"] == 0
    assert after["totals"]["original_amount_cents"] == 0


# ================================================================== 更正校验

def test_correction_validation_and_no_writeback(client):
    c, db_file = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    seed_box(c, "B2", "S1")
    m = month_str(-1)
    loan = make_loan(c, db_file, "R1", "C1", None, None, [
        ("B1", at(m, 5, 8), at(m, 10, 8))])

    # 早于交付
    correct(c, "X1", loan.ticket_id, "B1", at(m, 4), expected=400)
    # 晚于系统实收
    correct(c, "X2", loan.ticket_id, "B1", at(m, 11), expected=400)
    # 箱不在票上
    correct(c, "X3", loan.ticket_id, "B9", at(m, 6), expected=404)
    # 未归还的箱不能更正
    c.post("/api/dispatch/reservations", headers=DISPATCH, json={
        "reservation_no": "R9", "customer_code": "C1", "box_count": 1,
        "allowed_stations": ["S1"],
        "latest_pickup_at": "2030-01-01T00:00:00+00:00"})
    t9 = c.post("/api/station/reservations/R9/ticket", headers=station("S1"),
                json={"box_codes": ["B2"]}).json()["id"]
    c.post(f"/api/station/tickets/{t9}/deliver", headers=station("S1"),
           json={"box_codes": ["B2"]})
    correct(c, "X4", t9, "B2", at(m, 6), expected=409)
    # 必填项
    r = c.post("/api/dispatch/billing/corrections", headers=DISPATCH, json={
        "ticket_id": loan.ticket_id, "box_code": "B1",
        "actual_returned_at": at(m, 6), "reason": "x"})
    assert r.status_code == 400
    r = c.post("/api/dispatch/billing/corrections", headers=DISPATCH, json={
        "correction_no": "X5", "ticket_id": loan.ticket_id,
        "box_code": "B1", "actual_returned_at": at(m, 6)})
    assert r.status_code == 400

    # 合法更正不改原借还记录、不改库存
    ok = correct(c, "X6", loan.ticket_id, "B1", at(m, 6))
    assert ok["repeated"] is False
    conn = sqlite3.connect(db_file)
    conn.row_factory = sqlite3.Row
    try:
        tb = conn.execute("SELECT * FROM ticket_boxes WHERE ticket_id = ?"
                          " AND box_code = 'B1'", (loan.ticket_id,)).fetchone()
        assert tb["returned_at"] == at(m, 10, 8)
        assert tb["status"] == "RETURNED"
        box = conn.execute("SELECT state FROM boxes WHERE code='B1'").fetchone()
        assert box["state"] == "AVAILABLE"
    finally:
        conn.close()


# ================================================================== 关账

def test_close_requires_ended_and_sequential_and_is_idempotent(client):
    c, db_file = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    prev2 = month_str(-2)
    prev = month_str(-1)
    make_loan(c, db_file, "R1", "C1", None, None, [
        ("B1", at(prev2, 20), at(prev2, 25, 12))])

    # 当月不能关
    close(c, "C1", month_str(0), expected=409)
    # 不能跳过最早的月份
    close(c, "C1", prev, expected=409)
    # 早于首次借出月份
    close(c, "C1", month_str(-3), expected=400)
    # 无借出记录的客户
    r = c.post("/api/dispatch/billing/close", headers=DISPATCH, json={
        "customer_code": "NOPE", "service_month": prev2})
    assert r.status_code == 404

    b1 = close(c, "C1", prev2)
    assert b1["service_month"] == prev2
    assert b1["status"] == "CLOSED"
    # 箱日 20..25（26 日 0 点前）=> 6 天，全在免费额度内
    assert b1["total_box_days"] == 6
    assert b1["billable_box_days"] == 0
    assert b1["original_amount_cents"] == 0
    assert b1["total_amount_cents"] == 0
    # 明细逐箱可追溯
    line = b1["lines"][0]
    assert line["box_code"] == "B1"
    assert line["reservation_no"] == "R1"
    assert len(line["occupied_dates"]) == 6

    # 重复关账返回原账单，不产生第二张
    again = close(c, "C1", prev2)
    assert again["id"] == b1["id"]
    assert again["repeated"] is True
    bills = c.get("/api/dispatch/billing/bills?customer_code=C1",
                  headers=DISPATCH).json()
    assert len(bills) == 1

    # 当月尚未结束，即使顺序轮到它也不能关
    close(c, "C1", month_str(0), expected=409)


def test_billed_amounts_beyond_free_allowance(client):
    c, db_file = client
    setup_two_stations(client)
    for b in ("B1", "B2"):
        seed_box(c, b, "S1")
    m = month_str(-1)
    # 同月 2 箱各占 15 天 => 30 箱日，免费 10，收 20*200=4000
    make_loan(c, db_file, "R1", "C1", None, None, [
        ("B1", at(m, 1), at(m, 15, 23)),
        ("B2", at(m, 1), at(m, 15, 23)),
    ])
    bill = close(c, "C1", m)
    assert bill["total_box_days"] == 30
    assert bill["free_box_days"] == 10
    assert bill["billable_box_days"] == 20
    assert bill["gross_amount_cents"] == 6000
    assert bill["discount_amount_cents"] == 2000
    assert bill["original_amount_cents"] == 4000
    assert bill["total_amount_cents"] == 4000
    # 已出账单可查，且能与待结明细区分
    got = c.get(f"/api/dispatch/billing/bills/{bill['id']}",
                headers=DISPATCH).json()
    assert got["customer_code"] == "C1"
    assert got["service_month"] == m
    d = get_pending(c, "C1", m)
    assert d["closed"] is True and d["bill_id"] == bill["id"]


# ================================================================== 更正与历史差额

def test_correction_on_open_month_bills_corrected_usage(client):
    c, db_file = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    m = month_str(-1)
    loan = make_loan(c, db_file, "R1", "C1", None, None, [
        ("B1", at(m, 1), at(m, 16, 23))])  # 16 天 => 6 个收费日
    correct(c, "COR1", loan.ticket_id, "B1", at(m, 5, 23))  # 改为 5 天
    detail = get_pending(c, "C1", m)
    assert detail["pending_adjustments"] == []
    assert detail["usage"]["totals"]["original_amount_cents"] == 0
    bill = close(c, "C1", m)
    assert bill["adjustment_cents"] == 0
    assert bill["original_amount_cents"] == 0
    assert bill["lines"][0]["billing_returned_at"].startswith(at(m, 5, 23))


def test_correction_after_close_posts_delta_to_earliest_open_month(client):
    c, db_file = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    sep = month_str(-2)
    oct_ = month_str(-1)
    loan = make_loan(c, db_file, "R1", "C1", None, None, [
        ("B1", at(sep, 1), at(sep, 16, 23))])  # 16 天 => 6 收费日 = 1200
    bill_sep = close(c, "C1", sep)
    assert bill_sep["original_amount_cents"] == 1200

    # 关账后更正：实际归还 sep-05 => 5 天，全免费 => 应冲减 1200
    cor = correct(c, "COR1", loan.ticket_id, "B1", at(sep, 5, 23))
    assert cor["closed_months"] == [sep]
    assert cor["adjustment_target_month"] == oct_
    assert cor["adjustments_total_cents"] == -1200
    adj = cor["adjustments"][0]
    assert adj["original_month"] == sep
    assert adj["original_bill_id"] == bill_sep["id"]
    assert adj["ticket_id"] == loan.ticket_id
    assert adj["box_code"] == "B1"
    assert adj["delta_cents"] == -1200

    # 原账单不变
    gone = c.get(f"/api/dispatch/billing/bills/{bill_sep['id']}",
                 headers=DISPATCH).json()
    assert gone["original_amount_cents"] == 1200
    assert gone["lines"][0]["billing_returned_at"] == at(sep, 16, 23)

    # 待结明细把差额挂在最早未关账月，并给出来源账单
    pending = get_pending(c, "C1", oct_)
    assert pending["pending_adjustment_cents"] == -1200
    assert pending["pending_adjustments"][0]["original_bill_id"] == \
        bill_sep["id"]

    # 关账十月：原始 0 + 差额 -1200 => 总额 -1200（允许为负）
    bill_oct = close(c, "C1", oct_)
    assert bill_oct["original_amount_cents"] == 0
    assert bill_oct["adjustment_cents"] == -1200
    assert bill_oct["total_amount_cents"] == -1200
    assert bill_oct["adjustments"][0]["original_month"] == sep
    assert bill_oct["adjustments"][0]["original_bill"] == bill_sep["id"]
    # 差额入账后不再挂待结
    assert get_pending(c, "C1", oct_)["pending_adjustment_cents"] == 0


def test_multiple_corrections_same_month_only_net_since_posted(client):
    c, db_file = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    sep = month_str(-2)
    oct_ = month_str(-1)
    loan = make_loan(c, db_file, "R1", "C1", None, None, [
        ("B1", at(sep, 1), at(sep, 21, 23))])  # 21 天 => 11 收费日 = 2200
    bill = close(c, "C1", sep)
    assert bill["original_amount_cents"] == 2200

    # 第一次更正：改为 sep-10 => 10 天，全免费 => -2200
    c1 = correct(c, "COR1", loan.ticket_id, "B1", at(sep, 10, 23))
    assert c1["adjustments_total_cents"] == -2200
    # 第二次更正（尚未关十月）：改为 sep-15 => 15 天 => 5 收费日=1000
    # 净差应相对“此前已入账 2200”=> 1000 - 2200 = -1200，而不是 -2200+?
    c2 = correct(c, "COR2", loan.ticket_id, "B1", at(sep, 15, 23))
    assert c2["adjustments_total_cents"] == -1200
    pending = get_pending(c, "C1", oct_)
    # 同一原服务月只保留一笔净差
    assert len(pending["pending_adjustments"]) == 1
    assert pending["pending_adjustment_cents"] == -1200
    bill_oct = close(c, "C1", oct_)
    assert bill_oct["adjustment_cents"] == -1200

    # 第三次更正发生在十月已关账后 => 挂到十一月，且仅相对已入账 1000 的差额。
    # 计费归还不得晚于系统实收（现在由 COR2 落实，系统时间仍是 sep-21），
    # 因此改为把时间前移到 sep-12（12 天 => 2 收费日 = 400），已入账 1000，
    # 净差 -600。
    c3 = correct(c, "COR3", loan.ticket_id, "B1", at(sep, 12, 23))
    assert c3["adjustment_target_month"] == month_str(0)
    assert c3["adjustments_total_cents"] == -600


def test_new_correction_supersedes_old_and_is_idempotent(client):
    c, db_file = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    m = month_str(-1)
    loan = make_loan(c, db_file, "R1", "C1", None, None, [
        ("B1", at(m, 1), at(m, 20, 23))])
    first = correct(c, "COR1", loan.ticket_id, "B1", at(m, 8, 23))
    second = correct(c, "COR2", loan.ticket_id, "B1", at(m, 5, 23))
    assert second["superseded_correction_no"] == "COR1"
    listing = c.get("/api/dispatch/billing/corrections?ticket_id="
                    f"{loan.ticket_id}", headers=DISPATCH).json()
    by_no = {x["correction_no"]: x for x in listing}
    assert by_no["COR1"]["superseded"] is True
    assert by_no["COR2"]["superseded"] is False
    # 生效的是新更正：仅 5 天
    usage = get_pending(c, "C1", m)["usage"]
    assert box_line(usage, "B1")["box_days"] == 5

    # 同一更正编号重试：回放首次结果，不改账
    usage_amt = usage["totals"]["original_amount_cents"]
    replay = correct(c, "COR2", loan.ticket_id, "B1", at(m, 3, 23))
    assert replay["repeated"] is True
    assert replay["correction_no"] == "COR2"
    after = get_pending(c, "C1", m)["usage"]
    assert after["totals"]["original_amount_cents"] == usage_amt
    assert box_line(after, "B1")["box_days"] == 5


def test_correction_reverting_to_system_time_clears_pending(client):
    """已关账后先更正、再更正回原值：待结差额必须清零，不能残留旧差额。"""
    c, db_file = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    m = month_str(-1)
    loan = make_loan(c, db_file, "R1", "C1", None, None, [
        ("B1", at(m, 1), at(m, 16, 23))])  # 16 天 => 1200
    close(c, "C1", m)
    first = correct(c, "COR1", loan.ticket_id, "B1", at(m, 5, 23))
    assert first["adjustments_total_cents"] == -1200
    # 再更正回原来的系统实收时刻 => 计费金额回到原账单，差额应为 0
    second = correct(c, "COR2", loan.ticket_id, "B1", at(m, 16, 23))
    assert second["adjustments_total_cents"] == 0
    assert get_pending(c, "C1", month_str(0))[
        "pending_adjustment_cents"] == 0
    # 随后更正为 5 日仍只产生一笔 -1200，不叠加
    third = correct(c, "COR3", loan.ticket_id, "B1", at(m, 5, 23))
    assert third["adjustments_total_cents"] == -1200
    assert get_pending(c, "C1", month_str(0))[
        "pending_adjustment_cents"] == -1200


def test_correction_reallocates_free_days_across_boxes_in_closed_month(client):
    """同一月两箱：早箱更正少占后，晚箱获得免费额度，净差按月合并。"""
    c, db_file = client
    setup_two_stations(client)
    for b in ("B1", "B2"):
        seed_box(c, b, "S1")
    m = month_str(-1)
    # T1(B1) 与 T2(B2) 均占 1..10 日；T1 票号先于 T2（随机 ID 不可控，
    # 这里改为构造：B1 占 1..6（6 天），B2 占 1..12（12 天））
    t1 = make_loan(c, db_file, "R1", "C1", None, None, [
        ("B1", at(m, 1), at(m, 6, 23))])
    t2 = make_loan(c, db_file, "R2", "C1", None, None, [
        ("B2", at(m, 1), at(m, 12, 23))])
    bill = close(c, "C1", m)
    # 共 18 箱日，免费 10，收费 8 => 1600
    assert bill["total_box_days"] == 18
    assert bill["billable_box_days"] == 8
    assert bill["original_amount_cents"] == 1600
    # B1 占 6 天，B2 占 12 天
    line1 = next(x for x in bill["lines"] if x["box_code"] == "B1")
    line2 = next(x for x in bill["lines"] if x["box_code"] == "B2")
    assert (line1["box_days"], line2["box_days"]) == (6, 12)
    # 更正 B1 至 1 日 => 总 13 箱日，免费 10，收费 3 => 600，整体冲减 1000
    cor = correct(c, "COR1", t1.ticket_id, "B1", at(m, 1, 23))
    tot = sum(a["delta_cents"] for a in cor["adjustments"])
    pending = get_pending(c, "C1", month_str(0))
    assert get_pending(c, "C1", m)["usage"]["totals"][
        "original_amount_cents"] == 600
    assert tot == -1000
    assert pending["pending_adjustment_cents"] == -1000
    # 关键：重算后 B1/B2 的收费日分布（免费额度重新分配）决定逐箱差额。
    now_lines = {x["box_code"]: x for x in get_pending(
        c, "C1", m)["usage"]["lines"]}
    expected = (
        now_lines["B1"]["amount_cents"] - line1["amount_cents"]
        + now_lines["B2"]["amount_cents"] - line2["amount_cents"]
    )
    assert expected == -1000
    per_box = {(a["ticket_id"], a["box_code"]): a["delta_cents"]
               for a in cor["adjustments"]}
    # B1 少 5 个箱日，但释放的免费额度未必全归自己 => 逐箱差额之和为 -1000
    assert sum(per_box.values()) == -1000


# ================================================================== 重启 / 竞跑

def test_unposted_correction_survives_restart_and_closes_once(client):
    c, db_file = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    sep = month_str(-2)
    oct_ = month_str(-1)
    loan = make_loan(c, db_file, "R1", "C1", None, None, [
        ("B1", at(sep, 1), at(sep, 16, 23))])
    close(c, "C1", sep)
    correct(c, "COR1", loan.ticket_id, "B1", at(sep, 5, 23))

    # 重启后：未入账更正仍在，待结明细可继续处理
    with TestClient(create_app(db_file)) as c2:
        pending = get_pending(c2, "C1", oct_)
        assert pending["pending_adjustment_cents"] == -1200
        bill = close(c2, "C1", oct_)
        assert bill["adjustment_cents"] == -1200
        # 再重启，重复关账返回原账单，差额不会二次入账
    with TestClient(create_app(db_file)) as c3:
        again = close(c3, "C1", oct_)
        assert again["id"] == bill["id"] and again["repeated"] is True
        assert get_pending(c3, "C1", oct_)["pending_adjustment_cents"] == 0


def test_race_correction_vs_close_lands_exactly_once(client):
    c, db_file = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    m = month_str(-1)  # 已结束的月份，可关
    loan = make_loan(c, db_file, "R1", "C1", None, None, [
        ("B1", at(m, 1), at(m, 16, 23))])  # 16 天 => 1200
    results = {}
    barrier = threading.Barrier(2)

    def do_close():
        barrier.wait()
        r = c.post("/api/dispatch/billing/close", headers=DISPATCH, json={
            "customer_code": "C1", "service_month": m})
        results["close"] = r.status_code

    def do_correct():
        barrier.wait()
        r = c.post("/api/dispatch/billing/corrections", headers=DISPATCH,
                   json={"correction_no": "RACE1", "ticket_id": loan.ticket_id,
                         "box_code": "B1",
                         "actual_returned_at": at(m, 5, 23),
                         "reason": "竞跑更正"})
        results["correct"] = r.status_code

    t1 = threading.Thread(target=do_close)
    t2 = threading.Thread(target=do_correct)
    t1.start(); t2.start(); t1.join(); t2.join()
    assert results == {"close": 200, "correct": 201}, results

    # 找到 m 月账单与后续月份的待结差额
    bills = c.get(f"/api/dispatch/billing/bills?customer_code=C1"
                  f"&service_month={m}", headers=DISPATCH).json()
    assert len(bills) == 1
    bill = bills[0]
    post = get_pending(c, "C1")  # 默认最早未关账月
    # 无论谁先落库，m 月账单金额 + 挂账差额必须恰好等于更正后应收 0，
    # 即更正恰好生效一次、既没漏也没在两个期间都收。
    line_amt = sum(x["amount_cents"] for x in bill["lines"])
    delta = get_pending(c, "C1", post["service_month"])[
        "pending_adjustment_cents"]
    assert bill["adjustment_cents"] + line_amt + delta == 0
    if bill["lines"][0]["billing_returned_at"] == at(m, 16, 23):
        # 关账先于更正：原账单不改，差额整笔挂到下一未关账月
        assert bill["adjustment_cents"] == 0
        assert line_amt == 1200 and delta == -1200
    else:
        # 更正先于关账：账单直接按 5 天（全免费）出账，无任何差额
        assert bill["lines"][0]["billing_returned_at"] == at(m, 5, 23)
        assert line_amt == 0 and delta == 0
        assert bill["total_amount_cents"] == 0
    # 待结差额最终只入账一次
    pending_entries = get_pending(c, "C1", post["service_month"])[
        "pending_adjustments"]
    assert sum(x["delta_cents"] for x in pending_entries) == delta
    # 原借还记录不被改动
    conn = sqlite3.connect(db_file)
    try:
        ret = conn.execute(
            "SELECT returned_at FROM ticket_boxes WHERE ticket_id=?"
            " AND box_code='B1'", (loan.ticket_id,)).fetchone()[0]
        assert ret == at(m, 16, 23)
    finally:
        conn.close()


def test_billing_leaves_old_interfaces_behaviour(client):
    """计费不把时间写回库存，借还接口行为保持原样。"""
    c, db_file = client
    setup_two_stations(client)
    seed_box(c, "B1", "S1")
    m = month_str(-1)
    loan = make_loan(c, db_file, "R1", "C1", None, None, [
        ("B1", at(m, 1), at(m, 10, 23))])
    correct(c, "COR1", loan.ticket_id, "B1", at(m, 3, 23))
    ticket = c.get(f"/api/station/tickets/{loan.ticket_id}",
                   headers=station("S1")).json()
    assert ticket["box_details"][0]["returned_at"] == at(m, 10, 23)
    av = c.get("/api/station/availability", headers=station("S1")).json()
    assert av["available_count"] == 1 and av["boxes"] == ["B1"]
    # 重复还箱仍按原接口语义拒绝
    r = c.post(f"/api/station/tickets/{loan.ticket_id}/return",
               headers=station("S1"), json={"box_codes": ["B1"]})
    assert r.status_code == 409
