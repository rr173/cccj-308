"""周转箱占用费月结。

计费只读取既有借还记录（``ticket_boxes`` / ``pickup_tickets`` /
``customer_reservations``），绝不回写库存或原借还票。唯一的“计费时间”
来自调度登记在 ``billing_corrections`` 的更正。

规则摘要
--------
* 按原取箱票上的每只箱，从**实际交付**到**实际收回**，全按 UTC 计。
* 自然日内只要存在非零占用时段即计 1 个箱日；正好 0 点还箱不计还箱当天。
* 未归还的箱计到该服务月结束；分批还箱各箱按自己的实收时间。
* 每个客户每个服务月前 10 个箱日免费，其余每个 200 分。
  免费顺序：占用日期、取箱票号、箱号。
* 更正会重新计算整个相关服务月（免费箱日会重新分配），不能只改单箱。
* 已关账月份的原账单不改；差额挂到客户**最早尚未关账**的月份，
  按原服务月/票/箱列明，并指向原账单。同一服务月多次更正时，
  以“此前已入账金额”为基线只出净差，允许为负。
* 每客户从首次借出月份起按月顺序关账；重复关账返回原账单。
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from .errors import bad_request, conflict, not_found
from .services import _get_ticket_any, _iso_dt, _log, _new_id, _now

UTC = timezone.utc
FREE_BOX_DAYS_PER_MONTH = 10
RATE_CENTS_PER_BOX_DAY = 200
FREE_ORDER = ["occupied_date", "ticket_id", "box_code"]


# ----------------------------------------------------------------------
# 时间与月份工具
# ----------------------------------------------------------------------

def _parse_time(value: Any, label: str) -> datetime:
    """宽容解析 ISO 8601 / unix 时间戳，统一为 UTC。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        raise bad_request(f"{label}不能为空")
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=UTC)
    else:
        text = str(value).strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            if text.isdigit():
                return datetime.fromtimestamp(int(text), tz=UTC)
            try:
                dt = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
            except ValueError as exc:
                raise bad_request(
                    f"{label} {value!r} 不是合法的 ISO 日期时间"
                ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def normalize_month(value: Any) -> str:
    """规整服务月为 ``YYYY-MM``；接受 YYYY-MM / YYYY-MM-DD / ISO 时间。"""
    if value is None or not str(value).strip():
        raise bad_request("必须提供服务月 service_month（YYYY-MM）")
    text = str(value).strip()
    if re.fullmatch(r"\d{4}-\d{1,2}", text):
        year, month = text.split("-")
    else:
        if re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}.*", text):
            text = text[:10]
        dt = _parse_time(text, "服务月")
        return dt.strftime("%Y-%m")
    y, m = int(year), int(month)
    if not 1 <= m <= 12:
        raise bad_request("服务月 service_month 不合法，应为 YYYY-MM")
    return f"{y:04d}-{m:02d}"


def _month_start(month: str) -> datetime:
    return datetime.strptime(month + "-01", "%Y-%m-%d").replace(tzinfo=UTC)


def next_month(month: str) -> str:
    year, mon = (int(x) for x in month.split("-"))
    mon += 1
    if mon > 12:
        year, mon = year + 1, 1
    return f"{year:04d}-{mon:02d}"


def _month_end(month: str) -> datetime:
    return _month_start(next_month(month))


def _month_of(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m")


def _month_sequence(first: str, last: str) -> list[str]:
    out: list[str] = []
    cur = first
    while cur <= last:
        out.append(cur)
        cur = next_month(cur)
    return out


def _dates_in_interval(start: datetime, end: datetime) -> list[str]:
    """[start, end) 覆盖到的 UTC 自然日。

    正好 0 点结束（end 为午夜）时，结束当天没有非零占用，自然不计入。
    这正是“正好零点还箱不计还箱当天”的实现。
    """
    if end <= start:
        return []
    last: date = (end - timedelta(microseconds=1)).date()
    cur = start.date()
    out: list[str] = []
    while cur <= last:
        out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


# ----------------------------------------------------------------------
# 单月用量计算（纯读）
# ----------------------------------------------------------------------

def _load_loans(conn: sqlite3.Connection, customer_code: str,
                month: str) -> list[tuple[sqlite3.Row, dict[str, Any]]]:
    """与某服务月有非零交集的借出箱（含更正后的实际归还时间）。

    时间比较一律在 Python 侧用解析后的 UTC 时间完成，避免旧库里
    ``Z`` 后缀/不同偏移的字符串做字典序比较时出错。
    """
    rows = conn.execute(
        """
        SELECT tb.ticket_id, tb.reservation_id, tb.box_code, tb.status,
               tb.delivered_at, tb.returned_at,
               r.reservation_no,
               bc.actual_returned_at AS corrected_returned_at,
               bc.correction_no      AS correction_no,
               bc.id                 AS correction_id
          FROM ticket_boxes tb
          JOIN customer_reservations r ON r.id = tb.reservation_id
          LEFT JOIN billing_corrections bc
                 ON bc.ticket_id = tb.ticket_id
                AND bc.box_code  = tb.box_code
                AND bc.superseded_by_id IS NULL
         WHERE r.customer_code = ?
           AND tb.delivered_at IS NOT NULL
           AND tb.status IN ('DELIVERED', 'RETURNED')
         ORDER BY tb.delivered_at, tb.ticket_id, tb.box_code
        """,
        (customer_code,),
    ).fetchall()
    out: list[tuple[sqlite3.Row, dict[str, Any]]] = []
    for row in rows:
        occ = _loan_occupancy(row, month)
        if occ is not None:
            out.append((row, occ))
    return out


def _loan_occupancy(row: sqlite3.Row, month: str) -> Optional[dict[str, Any]]:
    """单笔借用在某月的实际占用（含更正后的归还时间）。"""
    start, end = _month_start(month), _month_end(month)
    delivered = _parse_time(row["delivered_at"], "交付时间")
    if row["corrected_returned_at"]:
        effective = _parse_time(row["corrected_returned_at"], "更正归还时间")
        source = "CORRECTION"
        correction_no = row["correction_no"]
    elif row["returned_at"]:
        effective = _parse_time(row["returned_at"], "实收时间")
        source = "SYSTEM"
        correction_no = None
    else:
        effective = None
        source = "UNRETURNED"
        correction_no = None

    occ_start = max(delivered, start)
    # 未归还：计到服务月结束（本模块口径，不写回库存）
    occ_end = min(effective, end) if effective is not None else end
    if occ_end <= occ_start:
        return None
    return {
        "ticket_id": row["ticket_id"],
        "reservation_id": row["reservation_id"],
        "reservation_no": row["reservation_no"],
        "box_code": row["box_code"],
        "delivered_at": _iso_dt(delivered),
        "billing_returned_at": _iso_dt(effective) if effective else None,
        "system_returned_at": (
            _iso_dt(_parse_time(row["returned_at"], "实收时间"))
            if row["returned_at"] else None
        ),
        "return_source": source,
        "correction_no": correction_no,
        "occupied_dates": _dates_in_interval(occ_start, occ_end),
    }


def compute_month(conn: sqlite3.Connection, customer_code: str,
                  month: str) -> dict[str, Any]:
    """计算某客户某服务月的完整计费明细（不落库）。

    同一自然日的占用按 (日期, 取箱票号, 箱号) 排序，前 10 个箱日免费；
    因此更正导致某箱少算时，免费额度会自动重新分配给后面的箱日。
    """
    month = normalize_month(month)
    loans: list[dict[str, Any]] = []
    units: list[tuple[str, str, str, int]] = []  # (date, ticket, box, loan idx)
    for _row, occ in _load_loans(conn, customer_code, month):
        idx = len(loans)
        loans.append(occ)
        for d in occ["occupied_dates"]:
            units.append((d, occ["ticket_id"], occ["box_code"], idx))

    units.sort(key=lambda u: (u[0], u[1], u[2]))
    free_count = min(FREE_BOX_DAYS_PER_MONTH, len(units))
    free_unit_keys = {(u[0], u[3]) for u in units[:free_count]}

    lines: list[dict[str, Any]] = []
    for idx, occ in enumerate(loans):
        free_dates = [
            d for d in occ["occupied_dates"] if (d, idx) in free_unit_keys
        ]
        paid_dates = [
            d for d in occ["occupied_dates"] if (d, idx) not in free_unit_keys
        ]
        box_days = len(occ["occupied_dates"])
        free_days = len(free_dates)
        billable_days = box_days - free_days
        lines.append({
            "ticket_id": occ["ticket_id"],
            "reservation_id": occ["reservation_id"],
            "reservation_no": occ["reservation_no"],
            "box_code": occ["box_code"],
            "delivered_at": occ["delivered_at"],
            "billing_returned_at": occ["billing_returned_at"],
            "system_returned_at": occ["system_returned_at"],
            "return_source": occ["return_source"],
            "correction_no": occ["correction_no"],
            "box_days": box_days,
            "free_days": free_days,
            "billable_days": billable_days,
            "gross_amount_cents": box_days * RATE_CENTS_PER_BOX_DAY,
            "discount_cents": free_days * RATE_CENTS_PER_BOX_DAY,
            "amount_cents": billable_days * RATE_CENTS_PER_BOX_DAY,
            "occupied_dates": occ["occupied_dates"],
            "free_dates": free_dates,
            "paid_dates": paid_dates,
        })
    lines.sort(key=lambda x: (x["ticket_id"], x["box_code"]))

    total_box_days = sum(x["box_days"] for x in lines)
    total_free_days = sum(x["free_days"] for x in lines)
    billable = total_box_days - total_free_days
    amount = billable * RATE_CENTS_PER_BOX_DAY
    paid_units = [
        {"date": u[0], "ticket_id": u[1], "box_code": u[2]}
        for u in units[free_count:]
    ]
    return {
        "customer_code": customer_code,
        "service_month": month,
        "period_start": _iso_dt(_month_start(month)),
        "period_end": _iso_dt(_month_end(month)),  # 右开区间
        "lines": lines,
        "totals": {
            "total_box_days": total_box_days,
            "free_box_days": total_free_days,
            "billable_box_days": billable,
            "gross_amount_cents": total_box_days * RATE_CENTS_PER_BOX_DAY,
            "discount_cents": total_free_days * RATE_CENTS_PER_BOX_DAY,
            "original_amount_cents": amount,
        },
        "free_policy": {
            "free_box_days_per_month": FREE_BOX_DAYS_PER_MONTH,
            "rate_cents_per_box_day": RATE_CENTS_PER_BOX_DAY,
            "order": FREE_ORDER,
            "explanation": (
                "同一服务月内所有占用箱日按（占用日期, 取箱票号, 箱号）"
                "升序排列，前 10 个箱日免费，其余每个箱日 200 分。"
            ),
        },
        "paid_units": paid_units,
    }


def _line_amounts(usage: dict[str, Any]) -> dict[tuple[str, str], int]:
    return {(x["ticket_id"], x["box_code"]): int(x["amount_cents"])
            for x in usage["lines"]}


# ----------------------------------------------------------------------
# 客户月份序列与关账进度
# ----------------------------------------------------------------------

def _first_delivery_month(conn: sqlite3.Connection,
                          customer_code: str) -> Optional[str]:
    row = conn.execute(
        """
        SELECT MIN(tb.delivered_at) AS first_delivery
          FROM ticket_boxes tb
          JOIN customer_reservations r ON r.id = tb.reservation_id
         WHERE r.customer_code = ? AND tb.delivered_at IS NOT NULL
        """,
        (customer_code,),
    ).fetchone()
    if row is None or row["first_delivery"] is None:
        return None
    return _month_of(_parse_time(row["first_delivery"], "交付时间"))


def _bill_row(conn: sqlite3.Connection, customer_code: str,
              month: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM billing_bills WHERE customer_code = ?"
        " AND service_month = ?",
        (customer_code, month),
    ).fetchone()


def _earliest_open_month(conn: sqlite3.Connection,
                         customer_code: str) -> Optional[str]:
    """客户最早尚未关账的服务月（从首次借出月份起顺延）。"""
    first = _first_delivery_month(conn, customer_code)
    if first is None:
        return None
    month = first
    # 当前月理论上一定未关账（只能关闭已结束月份），循环必然终止
    while _bill_row(conn, customer_code, month) is not None:
        month = next_month(month)
    return month


def _closed_through(conn: sqlite3.Connection,
                    customer_code: str) -> Optional[str]:
    first = _first_delivery_month(conn, customer_code)
    if first is None:
        return None
    last: Optional[str] = None
    month = first
    while _bill_row(conn, customer_code, month) is not None:
        last = month
        month = next_month(month)
    return last


def _customers_with_loans(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT customer_code FROM customer_reservations"
        " WHERE EXISTS ("
        "   SELECT 1 FROM ticket_boxes tb"
        "    WHERE tb.reservation_id = customer_reservations.id"
        "      AND tb.delivered_at IS NOT NULL)"
        " ORDER BY customer_code"
    ).fetchall()
    return [r["customer_code"] for r in rows]


# ----------------------------------------------------------------------
# 更正
# ----------------------------------------------------------------------

def _billed_baseline(conn: sqlite3.Connection, customer_code: str,
                     month: str) -> tuple[dict[tuple[str, str], int],
                                          Optional[sqlite3.Row]]:
    """已出账单月份当前的计费基线（原账单行 + 已入账/待入账更正）。

    若某票某箱存在待入账（PENDING）更正，基线取该更正的 previous 金额，
    即“此前已入账金额”；若最新更正是已入账（ISSUED），取它的 new 金额。
    """
    bill = _bill_row(conn, customer_code, month)
    if bill is None:
        return {}, None
    base: dict[tuple[str, str], int] = {}
    for line in conn.execute(
        "SELECT ticket_id, box_code, amount_cents FROM billing_bill_lines"
        " WHERE bill_id = ?", (bill["id"],),
    ).fetchall():
        base[(line["ticket_id"], line["box_code"])] = int(line["amount_cents"])
    for adj in conn.execute(
        "SELECT * FROM billing_adjustments"
        " WHERE customer_code = ? AND original_month = ? ORDER BY id",
        (customer_code, month),
    ).fetchall():
        key = (adj["ticket_id"], adj["box_code"])
        if adj["status"] == "ISSUED":
            base[key] = int(adj["new_amount_cents"])
        else:
            base[key] = int(adj["previous_amount_cents"])
    return base, bill


def _latest_pending_adjustment(
    conn: sqlite3.Connection, customer_code: str, original_month: str,
    ticket_id: str, box_code: str,
) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM billing_adjustments"
        " WHERE customer_code = ? AND original_month = ? AND ticket_id = ?"
        "   AND box_code = ? AND status = 'PENDING'"
        " ORDER BY id DESC LIMIT 1",
        (customer_code, original_month, ticket_id, box_code),
    ).fetchone()


def _record_adjustment(
    conn: sqlite3.Connection, *, customer_code: str, target_month: str,
    original_month: str, original_bill_id: str, ticket_id: str,
    reservation_id: Optional[str], reservation_no: Optional[str],
    box_code: str, baseline: int, corrected: int, correction_id: int,
    correction_no: str, reason: str,
) -> Optional[dict[str, Any]]:
    """记录（或更新同一待入账的）历史差额；净差为 0 时清掉待入账项。"""
    delta = corrected - baseline
    pending = _latest_pending_adjustment(
        conn, customer_code, original_month, ticket_id, box_code
    )
    ts = _now()
    if pending is not None and pending["target_month"] == target_month:
        if delta == 0:
            # 更正后又回到原值：不能留下旧的待入账差额
            conn.execute(
                "DELETE FROM billing_adjustments WHERE id = ? AND"
                " status = 'PENDING'", (pending["id"],),
            )
            return None
        # 同一原服务月再次更正：只保留“此前已入账金额以来的净差”
        conn.execute(
            "UPDATE billing_adjustments SET new_amount_cents = ?,"
            " delta_cents = ?, correction_id = ?, correction_no = ?,"
            " reason = ?, reservation_id = ?, reservation_no = ?,"
            " created_at = ? WHERE id = ?",
            (corrected, corrected - int(pending["previous_amount_cents"]),
             correction_id, correction_no, reason, reservation_id,
             reservation_no, ts, pending["id"]),
        )
        row = conn.execute(
            "SELECT * FROM billing_adjustments WHERE id = ?", (pending["id"],)
        ).fetchone()
    else:
        if delta == 0:
            return None
        cur = conn.execute(
            "INSERT INTO billing_adjustments"
            " (customer_code, target_month, original_month, original_bill_id,"
            "  ticket_id, reservation_id, reservation_no, box_code,"
            "  previous_amount_cents, new_amount_cents, delta_cents,"
            "  correction_id, correction_no, reason, status, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'PENDING', ?)",
            (customer_code, target_month, original_month, original_bill_id,
             ticket_id, reservation_id, reservation_no, box_code,
             baseline, corrected, delta, correction_id, correction_no,
             reason, ts),
        )
        row = conn.execute(
            "SELECT * FROM billing_adjustments WHERE id = ?",
            (cur.lastrowid,),
        ).fetchone()
    return {k: row[k] for k in row.keys()}


def _correction_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = {k: row[k] for k in row.keys()}
    d["superseded"] = row["superseded_by_id"] is not None
    return d


def _correction_by_no(conn: sqlite3.Connection,
                      correction_no: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM billing_corrections WHERE correction_no = ?",
        (correction_no,),
    ).fetchone()


def record_correction(db, payload: dict, actor: str = "dispatch") -> dict:
    """调度登记计费更正；重试同一更正编号不重复生效。"""
    payload = payload or {}
    correction_no = _pick(payload, "correction_no", "correction_id",
                          "correction_number", "no", "id")
    ticket_key = _pick(payload, "ticket_id", "ticket_no", "pickup_ticket_id",
                       "pickup_ticket_no", "ticket", "reservation_no",
                       "reservation_id")
    box_code = _pick(payload, "box_code", "box", "box_no")
    actual_raw = _pick(payload, "actual_returned_at", "actual_return_at",
                       "actual_return_time", "actual_returned_time",
                       "confirmed_returned_at", "returned_at", "actual_return")
    reason = _pick(payload, "reason", "note", "remark", "correction_reason")

    if correction_no is None or not str(correction_no).strip():
        raise bad_request("必须提供更正编号 correction_no")
    if ticket_key is None or not str(ticket_key).strip():
        raise bad_request("必须提供更正所属的取箱票 ticket_id")
    if box_code is None or not str(box_code).strip():
        raise bad_request("必须提供要更正的箱号 box_code")
    if reason is None or not str(reason).strip():
        raise bad_request("计费更正必须写明原因 reason")
    correction_no = str(correction_no).strip()
    box_code = str(box_code).strip()
    actual = _parse_time(actual_raw, "确认的实际归还时间")

    with db.tx() as conn:
        existing = _correction_by_no(conn, correction_no)
        if existing is not None:
            # 幂等重试：直接回放首次结果，绝不再改一次账。
            out = _correction_dict(existing)
            out["repeated"] = True
            out["adjustments"] = [
                {k: r[k] for k in r.keys()}
                for r in conn.execute(
                    "SELECT * FROM billing_adjustments WHERE correction_id = ?"
                    " ORDER BY id", (existing["id"],),
                ).fetchall()
            ]
            return out

        t = _get_ticket_any(conn, str(ticket_key))
        tid = t["id"]
        tb = conn.execute(
            "SELECT * FROM ticket_boxes WHERE ticket_id = ? AND box_code = ?",
            (tid, box_code),
        ).fetchone()
        if tb is None:
            raise not_found(
                f"箱 {box_code} 不在取箱票 {tid} 上，无法登记计费更正"
            )
        if tb["status"] != "RETURNED":
            raise conflict(
                f"箱 {box_code} 在取箱票 {tid} 上的状态为 {tb['status']}，"
                "只有已实际收回的箱才能登记计费更正"
            )
        delivery = _parse_time(tb["delivered_at"], "交付时间")
        system_returned = _parse_time(tb["returned_at"], "系统实收时间")
        if actual < delivery:
            raise bad_request(
                f"计费归还时间 {_iso_dt(actual)} 不得早于交付时间 "
                f"{_iso_dt(delivery)}"
            )
        if actual > system_returned:
            raise bad_request(
                f"计费归还时间 {_iso_dt(actual)} 不得晚于系统记录的实收时间 "
                f"{_iso_dt(system_returned)}"
            )

        r = conn.execute(
            "SELECT * FROM customer_reservations WHERE id = ?",
            (tb["reservation_id"],),
        ).fetchone()
        customer_code = r["customer_code"]
        prior = conn.execute(
            "SELECT * FROM billing_corrections"
            " WHERE ticket_id = ? AND box_code = ?"
            "   AND superseded_by_id IS NULL ORDER BY id DESC LIMIT 1",
            (tid, box_code),
        ).fetchone()

        ts = _now()
        cur = conn.execute(
            "INSERT INTO billing_corrections"
            " (correction_no, customer_code, ticket_id, reservation_id,"
            "  box_code, delivered_at, system_returned_at,"
            "  actual_returned_at, reason, actor, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (correction_no, customer_code, tid, tb["reservation_id"],
             box_code, _iso_dt(delivery), _iso_dt(system_returned),
             _iso_dt(actual), str(reason).strip(), actor, ts),
        )
        correction_id = int(cur.lastrowid)
        if prior is not None:
            conn.execute(
                "UPDATE billing_corrections SET superseded_by_id = ?"
                " WHERE id = ?",
                (correction_id, prior["id"]),
            )

        # 受影响服务月：交付月 .. 系统实收月（更正只会让实际归还更早）
        affected_months = _month_sequence(_month_of(delivery),
                                          _month_of(system_returned))
        target_month = _earliest_open_month(conn, customer_code)
        applied: list[dict[str, Any]] = []
        closed_months: list[str] = []
        open_months: list[str] = []
        for month in affected_months:
            bill = _bill_row(conn, customer_code, month)
            if bill is None:
                open_months.append(month)
                continue  # 未关账：关账时按更正后用量直接出账
            closed_months.append(month)
            usage = compute_month(conn, customer_code, month)
            corrected = _line_amounts(usage)
            baseline, _ = _billed_baseline(conn, customer_code, month)
            keys = set(corrected) | set(baseline)
            for t_key, box in sorted(keys):
                new_amount = int(corrected.get((t_key, box), 0))
                old_amount = int(baseline.get((t_key, box), 0))
                line = next(
                    (x for x in usage["lines"]
                     if x["ticket_id"] == t_key
                     and x["box_code"] == box), None
                )
                recorded = _record_adjustment(
                    conn,
                    customer_code=customer_code,
                    target_month=target_month,
                    original_month=month,
                    original_bill_id=bill["id"],
                    ticket_id=t_key,
                    reservation_id=(line["reservation_id"] if line
                                    else tb["reservation_id"]),
                    reservation_no=(line["reservation_no"] if line
                                    else r["reservation_no"]),
                    box_code=box,
                    baseline=old_amount,
                    corrected=new_amount,
                    correction_id=correction_id,
                    correction_no=correction_no,
                    reason=str(reason).strip(),
                )
                if recorded is not None and int(recorded["delta_cents"]) != 0:
                    applied.append(recorded)

        _log(conn, "BILLING_CORRECTION", actor,
             f"客户 {customer_code} 取箱票 {tid} 箱 {box_code} 计费归还时间"
             f"更正为 {_iso_dt(actual)}（系统实收 {_iso_dt(system_returned)}）；"
             f"原因：{reason}"
             + (f"；取代旧更正 {prior['correction_no']}" if prior else "")
             + (f"；历史差额挂 {target_month}" if applied else ""),
             box_code=box_code, reason=str(reason).strip(),
             reservation_id=tb["reservation_id"], ticket_id=tid)

        row = conn.execute(
            "SELECT * FROM billing_corrections WHERE id = ?", (correction_id,)
        ).fetchone()
        out = _correction_dict(row)
        out["repeated"] = False
        out["customer_code"] = customer_code
        out["affected_months"] = affected_months
        out["closed_months"] = closed_months
        out["open_months"] = open_months
        out["adjustment_target_month"] = target_month if applied else None
        out["adjustments"] = applied
        out["adjustments_total_cents"] = sum(
            int(a["delta_cents"]) for a in applied
        )
        out["superseded_correction_no"] = (
            prior["correction_no"] if prior else None
        )
        out["message"] = (
            f"计费更正 {correction_no} 已登记；未关账月份按更正后用量出账"
            + (f"，{len(applied)} 笔历史差额挂到客户最早未关账月 "
               f"{target_month}" if applied else "，无需历史差额调整")
        )
        return out


def list_corrections(db, customer_code: Optional[str] = None,
                     ticket_id: Optional[str] = None) -> list[dict]:
    sql = "SELECT * FROM billing_corrections WHERE 1=1"
    params: list[Any] = []
    if customer_code:
        sql += " AND customer_code = ?"
        params.append(customer_code)
    if ticket_id:
        sql += " AND ticket_id = ?"
        params.append(ticket_id)
    sql += " ORDER BY id DESC"
    with db.read() as conn:
        return [_correction_dict(r) for r in conn.execute(sql, params)]


# ----------------------------------------------------------------------
# 待结明细 / 关账 / 账单查询
# ----------------------------------------------------------------------

def _pending_adjustments(conn: sqlite3.Connection, customer_code: str,
                         target_month: str,
                         status: str = "PENDING") -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM billing_adjustments WHERE customer_code = ?"
        " AND target_month = ? AND status = ? ORDER BY original_month, id",
        (customer_code, target_month, status),
    ).fetchall()
    return [{k: r[k] for k in r.keys()} for r in rows]


def pending_detail(db, customer_code: str,
                   service_month: Optional[str] = None) -> dict:
    customer_code = str(customer_code).strip()
    with db.read() as conn:
        first = _first_delivery_month(conn, customer_code)
        if first is None:
            raise not_found(f"客户 {customer_code} 没有借出记录，无待结费用")
        next_open = _earliest_open_month(conn, customer_code)
        month = (normalize_month(service_month) if service_month
                 else next_open)
        if month < first:
            raise bad_request(
                f"服务月 {month} 早于客户首次借出月份 {first}，无计费"
            )
        usage = compute_month(conn, customer_code, month)
        bill = _bill_row(conn, customer_code, month)
        pending = _pending_adjustments(conn, customer_code, month)
        adj_total = sum(int(a["delta_cents"]) for a in pending)
        out = {
            "customer_code": customer_code,
            "first_delivery_month": first,
            "closed_through": _closed_through(conn, customer_code),
            "next_close_month": next_open,
            "service_month": month,
            "is_next_close_month": month == next_open,
            "closed": bill is not None,
            "bill_id": bill["id"] if bill is not None else None,
            "period_end_is_exclusive": True,
            "usage": usage,
            "lines": usage["lines"],
            "totals": usage["totals"],
            "free_policy": usage["free_policy"],
            "pending_adjustments": pending,
            "pending_adjustment_cents": adj_total,
            "projected_total_cents": (
                int(usage["totals"]["original_amount_cents"]) + adj_total
            ),
        }
        if bill is not None:
            out["bill"] = _bill_dict(conn, bill)
        return out


def pending_overview(db) -> list[dict]:
    with db.read() as conn:
        out: list[dict] = []
        for customer in _customers_with_loans(conn):
            first = _first_delivery_month(conn, customer)
            next_open = _earliest_open_month(conn, customer)
            pending = _pending_adjustments(conn, customer, next_open or "")
            out.append({
                "customer_code": customer,
                "first_delivery_month": first,
                "closed_through": _closed_through(conn, customer),
                "next_close_month": next_open,
                "next_close_ready": (
                    next_open is not None
                    and _month_end(next_open) <= datetime.now(UTC)
                ),
                "pending_adjustment_cents": sum(
                    int(a["delta_cents"]) for a in pending
                ),
                "pending_adjustment_count": len(pending),
            })
        return out


def close_month(db, customer_code: str, service_month: str,
                actor: str = "dispatch") -> dict:
    """顺序关账：同时确认当月原始费用与挂在本月的历史差额。"""
    customer_code = str(customer_code).strip()
    month = normalize_month(service_month)
    with db.tx() as conn:
        existing = _bill_row(conn, customer_code, month)
        if existing is not None:
            # 重复关账返回原账单（不重算、不重复记账）
            out = _bill_dict(conn, existing)
            out["repeated"] = True
            out["message"] = (
                f"客户 {customer_code} 服务月 {month} 已关账，返回原账单"
                f" {existing['id']}"
            )
            return out

        first = _first_delivery_month(conn, customer_code)
        if first is None:
            raise not_found(f"客户 {customer_code} 没有借出记录，无法关账")
        if month < first:
            raise bad_request(
                f"服务月 {month} 早于客户首次借出月份 {first}，无账可关"
            )
        next_open = _earliest_open_month(conn, customer_code)
        if month != next_open:
            raise conflict(
                f"客户 {customer_code} 必须从 {first} 起按月依次关账；"
                f"当前应关闭 {next_open}，不能跳过或倒序关闭 {month}"
            )
        if _month_end(month) > datetime.now(UTC):
            raise conflict(
                f"服务月 {month} 尚未结束（结束于 {_iso_dt(_month_end(month))}），"
                "只能关闭已结束的月份"
            )

        usage = compute_month(conn, customer_code, month)
        pending = _pending_adjustments(conn, customer_code, month)
        adj_total = sum(int(a["delta_cents"]) for a in pending)
        original = int(usage["totals"]["original_amount_cents"])
        total = original + adj_total
        bill_id = _new_id("BILL")
        ts = _now()
        conn.execute(
            "INSERT INTO billing_bills"
            " (id, customer_code, service_month, period_start, period_end,"
            "  status, total_box_days, free_box_days, billable_box_days,"
            "  gross_amount_cents, discount_amount_cents,"
            "  original_amount_cents, adjustment_cents, total_amount_cents,"
            "  created_at) VALUES (?,?,?,?,?, 'CLOSED', ?,?,?,?,?,?,?,?,?)",
            (bill_id, customer_code, month, usage["period_start"],
             usage["period_end"], usage["totals"]["total_box_days"],
             usage["totals"]["free_box_days"],
             usage["totals"]["billable_box_days"],
             usage["totals"]["gross_amount_cents"],
             usage["totals"]["discount_cents"], original, adj_total, total,
             ts),
        )
        for line in usage["lines"]:
            conn.execute(
                "INSERT INTO billing_bill_lines"
                " (bill_id, ticket_id, reservation_id, reservation_no,"
                "  box_code, delivered_at, billing_returned_at,"
                "  system_returned_at, return_source, correction_no,"
                "  box_days, free_days, billable_days, gross_amount_cents,"
                "  discount_cents, amount_cents, occupied_dates, free_dates,"
                "  paid_dates, detail_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (bill_id, line["ticket_id"], line["reservation_id"],
                 line["reservation_no"], line["box_code"],
                 line["delivered_at"], line["billing_returned_at"],
                 line["system_returned_at"], line["return_source"],
                 line["correction_no"], line["box_days"], line["free_days"],
                 line["billable_days"], line["gross_amount_cents"],
                 line["discount_cents"], line["amount_cents"],
                 json.dumps(line["occupied_dates"], ensure_ascii=False),
                 json.dumps(line["free_dates"], ensure_ascii=False),
                 json.dumps(line["paid_dates"], ensure_ascii=False),
                 json.dumps(line, ensure_ascii=False)),
            )
        for adj in pending:
            conn.execute(
                "UPDATE billing_adjustments SET status = 'ISSUED', bill_id = ?"
                " WHERE id = ? AND status = 'PENDING'",
                (bill_id, adj["id"]),
            )
        _log(conn, "BILLING_MONTH_CLOSED", actor,
             f"客户 {customer_code} 服务月 {month} 关账：原始费用 "
             f"{original} 分，历史差额 {adj_total} 分，合计 {total} 分"
             f"（账单 {bill_id}）",
             reason=None)
        bill = conn.execute(
            "SELECT * FROM billing_bills WHERE id = ?", (bill_id,)
        ).fetchone()
        out = _bill_dict(conn, bill)
        out["repeated"] = False
        out["message"] = (
            f"客户 {customer_code} 服务月 {month} 已关账，账单 {bill_id}"
        )
        return out


def _bill_dict(conn: sqlite3.Connection, bill: sqlite3.Row) -> dict[str, Any]:
    lines = []
    for r in conn.execute(
        "SELECT * FROM billing_bill_lines WHERE bill_id = ?"
        " ORDER BY ticket_id, box_code", (bill["id"],),
    ).fetchall():
        lines.append({
            "ticket_id": r["ticket_id"],
            "reservation_id": r["reservation_id"],
            "reservation_no": r["reservation_no"],
            "box_code": r["box_code"],
            "delivered_at": r["delivered_at"],
            "billing_returned_at": r["billing_returned_at"],
            "system_returned_at": r["system_returned_at"],
            "return_source": r["return_source"],
            "correction_no": r["correction_no"],
            "box_days": r["box_days"],
            "free_days": r["free_days"],
            "billable_days": r["billable_days"],
            "gross_amount_cents": r["gross_amount_cents"],
            "discount_cents": r["discount_cents"],
            "amount_cents": r["amount_cents"],
            "occupied_dates": json.loads(r["occupied_dates"] or "[]"),
            "free_dates": json.loads(r["free_dates"] or "[]"),
            "paid_dates": json.loads(r["paid_dates"] or "[]"),
        })
    adjustments = conn.execute(
        "SELECT * FROM billing_adjustments WHERE bill_id = ?"
        " ORDER BY original_month, ticket_id, box_code", (bill["id"],),
    ).fetchall()
    adj_lines = []
    for a in adjustments:
        d = {k: a[k] for k in a.keys()}
        # 明确指向原账单与原服务月/票/箱
        d["original_bill"] = a["original_bill_id"]
        adj_lines.append(d)
    d = {k: bill[k] for k in bill.keys()}
    d.update({
        "bill_id": bill["id"],
        "bill_no": bill["id"],
        "lines": lines,
        "adjustments": adj_lines,
        "free_policy": {
            "free_box_days_per_month": FREE_BOX_DAYS_PER_MONTH,
            "rate_cents_per_box_day": RATE_CENTS_PER_BOX_DAY,
            "order": FREE_ORDER,
        },
        "period_end_is_exclusive": True,
    })
    return d


def list_bills(db, customer_code: Optional[str] = None,
               service_month: Optional[str] = None) -> list[dict]:
    sql = "SELECT * FROM billing_bills WHERE 1=1"
    params: list[Any] = []
    if customer_code:
        sql += " AND customer_code = ?"
        params.append(customer_code)
    if service_month:
        sql += " AND service_month = ?"
        params.append(normalize_month(service_month))
    sql += " ORDER BY customer_code, service_month"
    with db.read() as conn:
        out = []
        for bill in conn.execute(sql, params).fetchall():
            d = _bill_dict(conn, bill)
            out.append(d)
        return out


def get_bill(db, bill_id: str) -> dict:
    with db.read() as conn:
        bill = conn.execute(
            "SELECT * FROM billing_bills WHERE id = ?", (bill_id,)
        ).fetchone()
        if bill is None:
            raise not_found(f"账单 {bill_id} 不存在")
        return _bill_dict(conn, bill)


def _pick(payload: dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in payload and payload[name] is not None:
            return payload[name]
    return None
