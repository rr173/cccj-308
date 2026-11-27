"""业务服务层。

核心不变量：
1. 一个箱同一时刻只有一种账面状态，AVAILABLE 时只属于一个站——所有状态
   迁移都用带预期状态的条件 UPDATE，rowcount 不符即整笔回滚。
2. 箱单外实物只进隔离记录，绝不改写箱的账面状态，因此不可能冲掉另一次
   在途交接或别站的可用箱。
3. 隔离箱只有调度跨单确认（对应另一张箱单的缺箱）才能释放为可用箱。
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from . import feasibility
from .errors import bad_request, conflict, forbidden, not_found, unauthorized
from .schemas import (
    BoxIn,
    CrossConfirmIn,
    ManifestIn,
    OpeningIn,
    ReturnConfirmIn,
    StationIn,
    SupplementIn,
    extract_box_codes,
    extract_station_codes,
    pick,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12].upper()}"


# ---------------- 借箱预约：时间与可行性核心 ----------------

def _parse_dt(value: Any) -> datetime:
    """宽容解析 ISO 8601；无时区后缀按 UTC 处理；兼容 unix 时间戳。"""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    else:
        text = str(value).strip()
        if not text:
            raise bad_request("最晚取箱时间不能为空")
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            # 纯数字字符串按 unix 秒时间戳处理
            if text.isdigit():
                return datetime.fromtimestamp(int(text), tz=timezone.utc)
            # 兼容 "YYYY-MM-DD HH:MM:SS"
            try:
                dt = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
            except ValueError as exc:
                raise bad_request(
                    f"最晚取箱时间 {value!r} 不是合法的 ISO 日期时间"
                ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso_dt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _is_due(deadline: str, now: datetime) -> bool:
    try:
        return _parse_dt(deadline) <= now
    except Exception:
        return False


def _expire_due(conn: sqlite3.Connection,
                now: Optional[datetime] = None) -> list[str]:
    """把已到最晚取箱时间且未交付的预约/票置为失效并释放锁定箱。

    必须在写事务内调用。已交付（DELIVERED）的预约不受期限影响，以便客户
    日后仍可按原票归还。返回被过期处理的预约 id 列表。
    """
    now = now or datetime.now(timezone.utc)
    ts = _iso_dt(now)
    due = conn.execute(
        "SELECT * FROM customer_reservations"
        " WHERE status = 'CONFIRMED' AND latest_pickup_at <= ?",
        (ts,),
    ).fetchall()
    expired_ids: list[str] = []
    for r in due:
        # 时间戳格式可能与归一化 ISO 字符串比较不一致，用解析结果复核
        if not _is_due(r["latest_pickup_at"], now):
            continue
        rid = r["id"]
        expired_ids.append(rid)
        ticket = conn.execute(
            "SELECT * FROM pickup_tickets WHERE reservation_id = ?", (rid,)
        ).fetchone()
        if ticket is not None and ticket["status"] == "ISSUED":
            for tb in conn.execute(
                "SELECT * FROM ticket_boxes WHERE ticket_id = ?"
                " AND status = 'LOCKED'",
                (ticket["id"],),
            ).fetchall():
                # LOCKED -> AVAILABLE，回到原签票站
                _transition_box(conn, tb["box_code"], "LOCKED",
                                "AVAILABLE", tb["station_code"])
                conn.execute(
                    "UPDATE ticket_boxes SET status = 'RELEASED'"
                    " WHERE id = ? AND status = 'LOCKED'",
                    (tb["id"],),
                )
            conn.execute(
                "UPDATE pickup_tickets SET status = 'EXPIRED', expired_at = ?"
                " WHERE id = ? AND status = 'ISSUED'",
                (ts, ticket["id"]),
            )
            _log(conn, "PICKUP_TICKET_EXPIRED", "system",
                 f"取箱票 {ticket['id']} 超过最晚取箱时间未交付而失效，"
                 "锁定箱已释放回本站可用库存",
                 station_code=ticket["station_code"],
                 manifest_id=None)
        conn.execute(
            "UPDATE customer_reservations SET status = 'EXPIRED',"
            " expired_at = ? WHERE id = ? AND status = 'CONFIRMED'",
            (ts, rid),
        )
        conn.execute(
            "UPDATE reservation_rebook_flags SET cleared_at = ?,"
            " cleared_reason = '预约已过期' WHERE reservation_id = ?"
            " AND cleared_at IS NULL", (ts, rid),
        )
        for st in conn.execute(
            "SELECT station_code FROM reservation_stations"
            " WHERE reservation_id = ?", (rid,)
        ).fetchall():
            _log(conn, "RESERVATION_EXPIRED", "system",
                 f"借箱预约 {r['reservation_no']} 到最晚取箱时间仍未交付，"
                 "自动失效并释放占用",
                 station_code=st["station_code"])
    return expired_ids


def sweep_expired(db) -> dict:
    """显式触发过期清扫（也供运维/测试确定性调用）。"""
    with db.tx() as conn:
        ids = _expire_due(conn)
        return {"ok": True, "expired": ids, "count": len(ids)}


def _station_index(conn: sqlite3.Connection) -> tuple[list[str], dict[str, int]]:
    rows = conn.execute("SELECT code FROM stations ORDER BY code").fetchall()
    codes = [r["code"] for r in rows]
    return codes, {code: i for i, code in enumerate(codes)}


def _available_supply(conn: sqlite3.Connection,
                      station_codes: list[str]) -> list[int]:
    """各站当前 AVAILABLE 箱数（不含在途/待查/LOCKED/借出）。"""
    supply = [0] * len(station_codes)
    idx = {c: i for i, c in enumerate(station_codes)}
    rows = conn.execute(
        "SELECT station_code, COUNT(*) AS n FROM boxes"
        " WHERE state = 'AVAILABLE' AND station_code IS NOT NULL"
        " GROUP BY station_code"
    ).fetchall()
    for r in rows:
        if r["station_code"] in idx:
            supply[idx[r["station_code"]]] = int(r["n"])
    return supply


def _rebook_flagged_ids(conn: sqlite3.Connection) -> set[str]:
    """仍处于“待改约”的预约：不占用可用量，也不参与可行性求解。"""
    return {
        r["reservation_id"] for r in conn.execute(
            "SELECT reservation_id FROM reservation_rebook_flags"
            " WHERE cleared_at IS NULL"
        ).fetchall()
    }


def _unsigned_demands(
    conn: sqlite3.Connection,
    station_idx: dict[str, int],
    now: datetime,
) -> list[feasibility.Demand]:
    """所有仍有效且未签票的预约需求。

    已签票（票 ISSUED/DELIVERED）的预约已通过 LOCKED/LENT 箱具体占用，
    其箱已不在 AVAILABLE supply 中，故不再作为存在性需求参与求解。
    被标记为“待改约”的预约不占用可用量，也不参与求解。
    """
    flagged = _rebook_flagged_ids(conn)
    rows = conn.execute(
        "SELECT r.* FROM customer_reservations r"
        " WHERE r.status = 'CONFIRMED'"
        " AND NOT EXISTS ("
        "   SELECT 1 FROM pickup_tickets t"
        "   WHERE t.reservation_id = r.id"
        "     AND t.status IN ('ISSUED','DELIVERED','RETURNED'))"
    ).fetchall()
    demands: list[feasibility.Demand] = []
    for r in rows:
        if r["id"] in flagged:
            continue
        if _is_due(r["latest_pickup_at"], now):
            continue
        stations = [
            x["station_code"]
            for x in conn.execute(
                "SELECT station_code FROM reservation_stations"
                " WHERE reservation_id = ? ORDER BY station_code",
                (r["id"],),
            ).fetchall()
        ]
        allowed = [station_idx[s] for s in stations if s in station_idx]
        demands.append(
            feasibility.Demand(r["id"], int(r["box_count"]), allowed)
        )
    return demands


def _feasibility_ok(conn: sqlite3.Connection) -> bool:
    """当前所有未签票有效预约是否能同时兑现（事务内，先清扫过期）。"""
    now = datetime.now(timezone.utc)
    _expire_due(conn, now)
    codes, idx = _station_index(conn)
    supply = _available_supply(conn, codes)
    demands = _unsigned_demands(conn, idx, now)
    return feasibility.can_fulfill(demands, supply)


def _assert_all_feasible(conn: sqlite3.Connection,
                         message: Optional[str] = None) -> None:
    """写事务内调用：若当前所有未签票有效预约不能同时兑现则 409 回滚。"""
    if not _feasibility_ok(conn):
        raise conflict(
            message
            or "容量校验未通过：该变动后，现有尚未过期、未取消、未交付的"
               "借箱预约无法在各自允许的站点一次取齐，本次提交已拒绝，"
               "现有预约及其签票状态不受影响"
        )


# ---------------- 小工具 ----------------

def _get(conn: sqlite3.Connection, table: str, key: str, label: str) -> sqlite3.Row:
    row = conn.execute(f"SELECT * FROM {table} WHERE code = ?", (key,)).fetchone()
    if row is None:
        raise not_found(f"{label} {key} 不存在")
    return row


def _get_manifest(conn: sqlite3.Connection, manifest_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM manifests WHERE id = ?", (manifest_id,)
    ).fetchone()
    if row is None:
        raise not_found(f"箱单 {manifest_id} 不存在")
    return row


def _log(
    conn: sqlite3.Connection,
    event_type: str,
    actor: str,
    detail: str,
    station_code: Optional[str] = None,
    box_code: Optional[str] = None,
    manifest_id: Optional[str] = None,
    reason: Optional[str] = None,
    reservation_id: Optional[str] = None,
    ticket_id: Optional[str] = None,
    work_order_id: Optional[str] = None,
) -> None:
    conn.execute(
        """INSERT INTO correction_events
           (event_type, box_code, manifest_id, station_code, actor, reason,
            detail, created_at, reservation_id, ticket_id, work_order_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (event_type, box_code, manifest_id, station_code, actor, reason,
         detail, _now(), reservation_id, ticket_id, work_order_id),
    )


def _idem_get(conn: sqlite3.Connection, key: Optional[str]) -> Optional[dict]:
    if not key:
        return None
    row = conn.execute(
        "SELECT response_json FROM idempotent_requests WHERE key = ?", (key,)
    ).fetchone()
    return json.loads(row["response_json"]) if row else None


def _idem_store(conn: sqlite3.Connection, key: Optional[str], payload: dict) -> None:
    if key:
        conn.execute(
            "INSERT OR IGNORE INTO idempotent_requests (key, response_json, created_at)"
            " VALUES (?,?,?)",
            (key, json.dumps(payload, ensure_ascii=False), _now()),
        )


def _transition_box(
    conn: sqlite3.Connection,
    box_code: str,
    expected: str,
    new_state: str,
    station_code: Optional[str],
) -> None:
    """条件状态迁移；被并发抢先时 rowcount=0，整笔事务回滚。"""
    cur = conn.execute(
        "UPDATE boxes SET state = ?, station_code = ?"
        " WHERE code = ? AND state = ?",
        (new_state, station_code, box_code, expected),
    )
    if cur.rowcount != 1:
        row = conn.execute(
            "SELECT state FROM boxes WHERE code = ?", (box_code,)
        ).fetchone()
        current = row["state"] if row else "不存在"
        raise conflict(
            f"箱 {box_code} 状态已被并发操作改变（当前：{current}），"
            "本次提交已拒绝以保证一箱只有一处可用"
        )


def _maybe_close(conn: sqlite3.Connection, manifest_id: str) -> None:
    """全部行项结清后自动关单，并给收发两站各留一条可见事件。"""
    m = _get_manifest(conn, manifest_id)
    if m["status"] != "OPENED":
        return
    pending = conn.execute(
        "SELECT 1 FROM manifest_lines WHERE manifest_id = ?"
        " AND status IN ('IN_TRANSIT','MISSING') LIMIT 1",
        (manifest_id,),
    ).fetchone()
    if pending:
        return
    conn.execute(
        "UPDATE manifests SET status = 'CLOSED' WHERE id = ?", (manifest_id,)
    )
    for st in (m["from_station"], m["to_station"]):
        _log(conn, "MANIFEST_CLOSED", "system",
             f"箱单 {manifest_id} 所有差异已结清并关单",
             station_code=st, manifest_id=manifest_id)


def _manifest_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


# ---------------- 管理端 ----------------

def create_station(db, data: StationIn) -> dict:
    with db.tx() as conn:
        exists = conn.execute(
            "SELECT 1 FROM stations WHERE code = ?", (data.code,)
        ).fetchone()
        if exists:
            raise conflict(f"站点 {data.code} 已存在")
        ts = _now()
        conn.execute(
            "INSERT INTO stations (code, name, created_at) VALUES (?,?,?)",
            (data.code, data.name, ts),
        )
        _log(conn, "STATION_CREATED", f"dispatch:{data.code}",
             f"登记站点 {data.code}（{data.name}）", station_code=data.code)
        return {"code": data.code, "name": data.name, "created_at": ts}


def register_box(db, data: BoxIn) -> dict:
    with db.tx() as conn:
        _get(conn, "stations", data.station_code, "站点")
        if conn.execute("SELECT 1 FROM boxes WHERE code = ?",
                        (data.code,)).fetchone():
            raise conflict(f"箱 {data.code} 已登记")
        ts = _now()
        conn.execute(
            "INSERT INTO boxes (code, state, station_code, created_at)"
            " VALUES (?,?,?,?)",
            (data.code, "AVAILABLE", data.station_code, ts),
        )
        _log(conn, "BOX_REGISTERED", f"dispatch:{data.station_code}",
             f"新箱 {data.code} 入站 {data.station_code}，转为可用",
             station_code=data.station_code, box_code=data.code)
        return {"code": data.code, "state": "AVAILABLE",
                "station_code": data.station_code, "created_at": ts}


# ---------------- 发送站：制单发运 ----------------

def create_manifest(db, data: ManifestIn, actor: str,
                    idem_key: Optional[str]) -> dict:
    with db.tx() as conn:
        replay = _idem_get(conn, idem_key)
        if replay is not None:
            return replay

        if data.from_station == data.to_station:
            raise bad_request("发送站与接收站不能相同")
        _get(conn, "stations", data.from_station, "发送站")
        _get(conn, "stations", data.to_station, "接收站")

        codes = [b.box_code for b in data.boxes]
        if len(codes) != len(set(codes)):
            raise bad_request("箱单内存在重复箱号")

        # 每只箱必须是发送站当前的可用箱；检查与扣减在同一写事务内
        for line in data.boxes:
            box = conn.execute(
                "SELECT * FROM boxes WHERE code = ?", (line.box_code,)
            ).fetchone()
            if box is None:
                raise bad_request(f"箱 {line.box_code} 未登记，不能制单")
            if box["state"] != "AVAILABLE" or box["station_code"] != data.from_station:
                raise conflict(
                    f"箱 {line.box_code} 不是 {data.from_station} 的可用箱"
                    f"（当前状态：{box['state']}），不能发运"
                )

        manifest_id = _new_id("MF")
        ts = _now()
        conn.execute(
            "INSERT INTO manifests (id, from_station, to_station, status, created_at)"
            " VALUES (?,?,?,'IN_TRANSIT',?)",
            (manifest_id, data.from_station, data.to_station, ts),
        )
        conn.executemany(
            "INSERT INTO manifest_lines (manifest_id, box_code, seal_no, status)"
            " VALUES (?,?,?,'IN_TRANSIT')",
            [(manifest_id, b.box_code, b.seal_no) for b in data.boxes],
        )

        # 发出即退出可用库存（在途，不属于任何站）
        for b in data.boxes:
            _transition_box(conn, b.box_code, "AVAILABLE",
                            "IN_TRANSIT", None)
            _log(conn, "BOX_SHIPPED", actor,
                 f"随箱单 {manifest_id} 从 {data.from_station} 发往 "
                 f"{data.to_station}，封签 {b.seal_no}",
                 station_code=data.from_station, box_code=b.box_code,
                 manifest_id=manifest_id)

        # 普通发运的额外闸门：已签票箱因不是 AVAILABLE 已在上面被挡；
        # 此处对剩余 AVAILABLE 箱重新做全局存在性求解——未签票预约没有
        # 承诺任何具体箱号/站点，故不会因“恰好选中某套临时可行箱”而误拒，
        # 只有移出后确实无法同时兑现所有有效预约时才整笔回滚。
        _assert_all_feasible(conn)

        _log(conn, "MANIFEST_SHIPPED", actor,
             f"箱单 {manifest_id} 发运，共 {len(data.boxes)} 箱",
             station_code=data.from_station, manifest_id=manifest_id)

        payload = {
            "id": manifest_id,
            "from_station": data.from_station,
            "to_station": data.to_station,
            "status": "IN_TRANSIT",
            "created_at": ts,
            "opened_at": None,
        }
        _idem_store(conn, idem_key, payload)
        return payload


# ---------------- 接收站：首次开封 ----------------

def record_opening(db, manifest_id: str, data: OpeningIn, actor: str,
                   station_code: str, idem_key: Optional[str]) -> dict:
    with db.tx() as conn:
        replay = _idem_get(conn, idem_key)
        if replay is not None:
            return replay

        m = _get_manifest(conn, manifest_id)
        if m["to_station"] != station_code:
            raise forbidden("只有接收站可以登记开封结果")
        if conn.execute(
            "SELECT 1 FROM openings WHERE manifest_id = ?", (manifest_id,)
        ).fetchone():
            raise conflict(
                "该箱单已首次开封，不能重复开封；后续实收请走补扫，"
                "差异走差异处理"
            )

        scan_codes = [s.box_code for s in data.scans]
        if len(scan_codes) != len(set(scan_codes)):
            raise bad_request("开封扫描结果中存在重复箱号")

        lines = {
            r["box_code"]: r
            for r in conn.execute(
                "SELECT * FROM manifest_lines WHERE manifest_id = ?",
                (manifest_id,),
            )
        }

        received: list[str] = []
        missing: list[str] = []
        extras: list[str] = []
        already_available: list[str] = []

        ts = _now()
        cur = conn.execute(
            "INSERT INTO openings (manifest_id, station_code, idempotency_key,"
            " note, created_at) VALUES (?,?,?,?,?)",
            (manifest_id, station_code, idem_key, data.note, ts),
        )
        opening_id = cur.lastrowid

        # 1) 箱单内的扫描：实收，在接收站恢复可用（维修停用的箱仍按实收
        #    登记实物去向，但保持停用，不能因到站就重新可用）
        for scan in data.scans:
            if scan.box_code in lines:
                line_row = conn.execute(
                    "SELECT * FROM manifest_lines WHERE manifest_id = ?"
                    " AND box_code = ?", (manifest_id, scan.box_code),
                ).fetchone()
                if line_row["status"] in ("RECEIVED", "RESOLVED_MISSING",
                                          "CROSS_RESOLVED"):
                    raise conflict(
                        f"箱 {scan.box_code} 已在箱单 {manifest_id} 上结清，"
                        "不能重复实收"
                    )
                box_now = conn.execute(
                    "SELECT * FROM boxes WHERE code = ?", (scan.box_code,)
                ).fetchone()
                disabled = (
                    box_now is not None and box_now["state"] == "DISABLED"
                )
                if disabled:
                    # 实物到站：停留 DISABLED，仅记录实收与到站站，不恢复可用
                    conn.execute(
                        "UPDATE boxes SET station_code = ? WHERE code = ?"
                        " AND state = 'DISABLED'",
                        (station_code, scan.box_code),
                    )
                    conn.execute(
                        "UPDATE manifest_lines SET status = 'RECEIVED'"
                        " WHERE manifest_id = ? AND box_code = ?",
                        (manifest_id, scan.box_code),
                    )
                    conn.execute(
                        "INSERT INTO opening_scans"
                        " (opening_id, box_code, seal_no) VALUES (?,?,?)",
                        (opening_id, scan.box_code, scan.seal_no),
                    )
                    received.append(scan.box_code)
                    _log(conn, "BOX_RECEIVED_WHILE_DISABLED", actor,
                         "开封实收维修停用箱，登记实物到站；箱仍保持停用，"
                         "验收合格前不进入可用库存",
                         station_code=station_code, box_code=scan.box_code,
                         manifest_id=manifest_id)
                    continue
                _transition_box(conn, scan.box_code, "IN_TRANSIT",
                                "AVAILABLE", station_code)
                conn.execute(
                    "UPDATE manifest_lines SET status = 'RECEIVED'"
                    " WHERE manifest_id = ? AND box_code = ?",
                    (manifest_id, scan.box_code),
                )
                conn.execute(
                    "INSERT INTO opening_scans (opening_id, box_code, seal_no)"
                    " VALUES (?,?,?)",
                    (opening_id, scan.box_code, scan.seal_no),
                )
                received.append(scan.box_code)
                _log(conn, "BOX_RECEIVED", actor,
                     f"开封实收，恢复 {station_code} 可用库存",
                     station_code=station_code, box_code=scan.box_code,
                     manifest_id=manifest_id)
                continue

            # 2) 箱单外实物：一律隔离，不动账面状态
            box = conn.execute(
                "SELECT * FROM boxes WHERE code = ?", (scan.box_code,)
            ).fetchone()
            note = "箱单外实物，隔离待调度确认来处"
            if box is not None:
                if box["state"] == "AVAILABLE":
                    note = (f"箱单外实物；账面仍是 {box['station_code']} 站"
                            "可用箱，隔离且不冲账")
                    already_available.append(scan.box_code)
                else:
                    note = (f"箱单外实物；账面状态为 {box['state']}，"
                            "属其他在途/差异交接，隔离且不冲账")
            conn.execute(
                "INSERT INTO quarantine_records"
                " (box_code, found_station, manifest_id, status, note, created_at)"
                " VALUES (?,?,?,'QUARANTINED',?,?)",
                (scan.box_code, station_code, manifest_id, note, ts),
            )
            extras.append(scan.box_code)
            _log(conn, "BOX_EXTRA_QUARANTINED", actor, note,
                 station_code=station_code, box_code=scan.box_code,
                 manifest_id=manifest_id)

        # 3) 箱单上未扫到的：缺箱待查；维修停用箱保持停用（不把停用当丢箱）
        for code, line in lines.items():
            if code not in set(scan_codes):
                box_now = conn.execute(
                    "SELECT * FROM boxes WHERE code = ?", (code,)
                ).fetchone()
                if box_now is not None and box_now["state"] == "DISABLED":
                    conn.execute(
                        "UPDATE manifest_lines SET status = 'MISSING'"
                        " WHERE manifest_id = ? AND box_code = ?",
                        (manifest_id, code),
                    )
                    missing.append(code)
                    _log(conn, "BOX_MISSING_WHILE_DISABLED", actor,
                         "首次开封未扫到维修停用箱，登记差异待查；箱仍保持"
                         "停用，不当作丢箱改变停用状态",
                         station_code=station_code, box_code=code,
                         manifest_id=manifest_id)
                    continue
                _transition_box(conn, code, "IN_TRANSIT", "MISSING", None)
                conn.execute(
                    "UPDATE manifest_lines SET status = 'MISSING'"
                    " WHERE manifest_id = ? AND box_code = ?",
                    (manifest_id, code),
                )
                missing.append(code)
                _log(conn, "BOX_MISSING", actor,
                     "首次开封未扫到，转为缺箱待查",
                     station_code=station_code, box_code=code,
                     manifest_id=manifest_id)

        conn.execute(
            "UPDATE manifests SET status = 'OPENED', opened_at = ? WHERE id = ?",
            (ts, manifest_id),
        )
        _log(conn, "OPENING_RECORDED", actor,
             f"首次开封：实收 {len(received)}，缺箱 {len(missing)}，"
             f"箱单外隔离 {len(extras)}",
             station_code=station_code, manifest_id=manifest_id)

        _maybe_close(conn, manifest_id)

        payload = {
            "manifest_id": manifest_id,
            "received": received,
            "missing": missing,
            "extra_quarantined": extras,
            "already_available_rejected": already_available,
            "note": data.note,
        }
        _idem_store(conn, idem_key, payload)
        return payload


# ---------------- 接收站：缺箱补扫 ----------------

def supplement_scan(db, manifest_id: str, data: SupplementIn, actor: str,
                    station_code: str, idem_key: Optional[str]) -> dict:
    with db.tx() as conn:
        replay = _idem_get(conn, idem_key)
        if replay is not None:
            return replay

        m = _get_manifest(conn, manifest_id)
        if m["to_station"] != station_code:
            raise forbidden("只有接收站可以补扫")
        if m["status"] == "IN_TRANSIT":
            raise conflict("箱单尚未首次开封，请先登记开封结果")
        if m["status"] == "CLOSED":
            raise conflict("箱单已结清关闭，不能再补扫")

        codes = [s.box_code for s in data.scans]
        if len(codes) != len(set(codes)):
            raise bad_request("补扫结果中存在重复箱号")

        opening = conn.execute(
            "SELECT id FROM openings WHERE manifest_id = ?", (manifest_id,)
        ).fetchone()

        received: list[str] = []
        for scan in data.scans:
            line = conn.execute(
                "SELECT * FROM manifest_lines WHERE manifest_id = ? AND box_code = ?",
                (manifest_id, scan.box_code),
            ).fetchone()
            if line is None:
                raise bad_request(
                    f"箱 {scan.box_code} 不在箱单 {manifest_id} 上；"
                    "箱单外实物只能在开封时登记隔离"
                )
            if line["status"] == "RECEIVED":
                raise conflict(
                    f"箱 {scan.box_code} 已入库，重复补扫被拒绝（不得二次入库）"
                )
            if line["status"] in ("RESOLVED_MISSING", "CROSS_RESOLVED"):
                raise conflict(
                    f"箱 {scan.box_code} 的差异已调度结清，不能再补扫入库"
                )
            # 条件迁移保证并发下不会与调度更正双重落库
            box_now = conn.execute(
                "SELECT * FROM boxes WHERE code = ?", (scan.box_code,)
            ).fetchone()
            disabled = box_now is not None and box_now["state"] == "DISABLED"
            if not disabled:
                _transition_box(conn, scan.box_code, "MISSING",
                                "AVAILABLE", station_code)
            else:
                conn.execute(
                    "UPDATE boxes SET station_code = ? WHERE code = ?"
                    " AND state = 'DISABLED'", (station_code, scan.box_code),
                )
            conn.execute(
                "UPDATE manifest_lines SET status = 'RECEIVED', resolved_at = ?"
                " WHERE manifest_id = ? AND box_code = ?",
                (_now(), manifest_id, scan.box_code),
            )
            conn.execute(
                "INSERT INTO opening_scans (opening_id, box_code, seal_no)"
                " VALUES (?,?,?)",
                (opening["id"], scan.box_code, scan.seal_no),
            )
            received.append(scan.box_code)
            if disabled:
                _log(conn, "BOX_SUPPLEMENT_WHILE_DISABLED", actor,
                     "缺箱补扫实收维修停用箱，登记实物到站；箱仍保持停用，"
                     "验收合格前不进入可用库存"
                     + (f"（{data.note}）" if data.note else ""),
                     station_code=station_code, box_code=scan.box_code,
                     manifest_id=manifest_id)
            else:
                _log(conn, "BOX_SUPPLEMENT_RECEIVED", actor,
                     f"缺箱补扫实收，恢复 {station_code} 可用库存"
                     + (f"（{data.note}）" if data.note else ""),
                     station_code=station_code, box_code=scan.box_code,
                     manifest_id=manifest_id)

        _maybe_close(conn, manifest_id)
        m = _get_manifest(conn, manifest_id)
        payload = {
            "manifest_id": manifest_id,
            "received": received,
            "manifest_status": m["status"],
        }
        _idem_store(conn, idem_key, payload)
        return payload


# ---------------- 调度：确认实物退回发送站 ----------------

def confirm_return(db, data: ReturnConfirmIn, actor: str) -> dict:
    with db.tx() as conn:
        m = _get_manifest(conn, data.manifest_id)
        line = conn.execute(
            "SELECT * FROM manifest_lines WHERE manifest_id = ? AND box_code = ?",
            (data.manifest_id, data.box_code),
        ).fetchone()
        if line is None:
            raise not_found(
                f"箱单 {data.manifest_id} 上没有箱 {data.box_code}"
            )
        if line["status"] != "MISSING":
            raise conflict(
                f"箱 {data.box_code} 当前行项状态为 {line['status']}，"
                "只有缺箱待查可以确认退回"
            )
        # 账面：缺箱 -> 退回发送站并恢复发送站可用；维修停用箱保持停用
        box_now = conn.execute(
            "SELECT * FROM boxes WHERE code = ?", (data.box_code,)
        ).fetchone()
        disabled = box_now is not None and box_now["state"] == "DISABLED"
        if not disabled:
            _transition_box(conn, data.box_code, "MISSING",
                            "AVAILABLE", m["from_station"])
        else:
            conn.execute(
                "UPDATE boxes SET station_code = ? WHERE code = ?"
                " AND state = 'DISABLED'",
                (m["from_station"], data.box_code),
            )
        conn.execute(
            "UPDATE manifest_lines SET status = 'RESOLVED_MISSING',"
            " resolved_at = ? WHERE manifest_id = ? AND box_code = ?",
            (_now(), data.manifest_id, data.box_code),
        )
        _log(conn, "BOX_RETURN_CONFIRMED", actor,
             f"调度确认实物退回发送站 {m['from_station']} 并登记去向"
             + ("；箱仍因维修工单停用，不恢复可用" if disabled
                else "并恢复其可用")
             + f"。理由：{data.reason}",
             station_code=m["from_station"], box_code=data.box_code,
             manifest_id=data.manifest_id, reason=data.reason)
        _maybe_close(conn, data.manifest_id)
        return {
            "ok": True,
            "message": f"箱 {data.box_code} 已按退回确认归回 {m['from_station']} 可用库存",
        }


# ---------------- 调度：隔离箱跨单确认 ----------------

def confirm_cross(db, data: CrossConfirmIn, actor: str) -> dict:
    with db.tx() as conn:
        q = conn.execute(
            "SELECT * FROM quarantine_records WHERE id = ?",
            (data.quarantine_id,),
        ).fetchone()
        if q is None:
            raise not_found(f"隔离记录 {data.quarantine_id} 不存在")
        if q["status"] != "QUARANTINED":
            raise conflict("该隔离记录已释放，不能重复确认")

        source = _get_manifest(conn, data.source_manifest_id)
        if source["id"] == q["manifest_id"]:
            raise bad_request(
                "来源箱单就是发现该箱的箱单；本箱单缺箱应直接由接收站补扫"
            )
        line = conn.execute(
            "SELECT * FROM manifest_lines WHERE manifest_id = ? AND box_code = ?",
            (data.source_manifest_id, q["box_code"]),
        ).fetchone()
        if line is None:
            raise bad_request(
                f"箱单 {data.source_manifest_id} 不含箱 {q['box_code']}，"
                "无法据此确认实际来处；隔离记录保持隔离，不能自行生成可用箱"
            )
        if line["status"] != "MISSING":
            raise conflict(
                f"来源箱单中该箱状态为 {line['status']}，并非缺箱，"
                "不能跨单确认"
            )

        found_station = q["found_station"]
        # 一次跨单确认：结清原缺箱 + 入当前站可用（原子完成）；
        # 若该箱正处于维修停用，则只登记实物去向，继续保持停用
        box_now = conn.execute(
            "SELECT * FROM boxes WHERE code = ?", (q["box_code"],)
        ).fetchone()
        disabled = box_now is not None and box_now["state"] == "DISABLED"
        if not disabled:
            _transition_box(conn, q["box_code"], "MISSING",
                            "AVAILABLE", found_station)
        else:
            conn.execute(
                "UPDATE boxes SET station_code = ? WHERE code = ?"
                " AND state = 'DISABLED'", (found_station, q["box_code"]),
            )
        conn.execute(
            "UPDATE manifest_lines SET status = 'CROSS_RESOLVED',"
            " resolved_at = ? WHERE manifest_id = ? AND box_code = ?",
            (_now(), data.source_manifest_id, q["box_code"]),
        )
        conn.execute(
            "UPDATE quarantine_records SET status = 'RELEASED',"
            " released_at = ?, release_reason = ? WHERE id = ?",
            (_now(), data.reason, data.quarantine_id),
        )
        detail_to = (
            f"隔离箱 {q['box_code']} 经调度确认实际来自在途箱单 "
            f"{data.source_manifest_id} 的缺箱，跨单结清并登记实物在 "
            f"{found_station}"
            + ("；箱仍因维修工单停用，不恢复可用" if disabled
               else "并释放入本站可用")
            + f"。理由：{data.reason}"
        )
        detail_from = (
            f"本箱单缺箱 {q['box_code']} 经调度确认实物在 {found_station}"
            f"（随箱单 {q['manifest_id']} 到达），跨单结清，不入本站库存。"
            f"理由：{data.reason}"
        )
        # 两站各留一条只与本站有关的更正记录
        _log(conn, "BOX_CROSS_RESOLVED", actor, detail_to,
             station_code=found_station, box_code=q["box_code"],
             manifest_id=q["manifest_id"], reason=data.reason)
        _log(conn, "BOX_CROSS_RESOLVED", actor, detail_from,
             station_code=source["from_station"], box_code=q["box_code"],
             manifest_id=data.source_manifest_id, reason=data.reason)

        _maybe_close(conn, data.source_manifest_id)
        return {
            "ok": True,
            "message": (
                f"隔离箱 {q['box_code']} 已结清箱单 {data.source_manifest_id} "
                f"的缺箱并释放为 {found_station} 可用箱"
            ),
        }


# ---------------- 查询 ----------------

def list_manifests(db, station_code: Optional[str], status: Optional[str]) -> list:
    sql = "SELECT * FROM manifests WHERE 1=1"
    params: list[Any] = []
    if station_code:
        sql += " AND (from_station = ? OR to_station = ?)"
        params += [station_code, station_code]
    if status:
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY created_at DESC"
    with db.read() as conn:
        return [_manifest_dict(r) for r in conn.execute(sql, params)]


def get_manifest_detail(db, manifest_id: str, station_code: Optional[str]) -> dict:
    with db.read() as conn:
        m = _get_manifest(conn, manifest_id)
        if station_code and m["from_station"] != station_code \
                and m["to_station"] != station_code:
            raise forbidden("只能查看与本站有关的箱单")
        lines = [
            {k: r[k] for k in ("box_code", "seal_no", "status", "resolved_at")}
            for r in conn.execute(
                "SELECT box_code, seal_no, status, resolved_at"
                " FROM manifest_lines WHERE manifest_id = ? ORDER BY id",
                (manifest_id,),
            )
        ]
        quarantined = [
            {k: r[k] for k in r.keys()}
            for r in conn.execute(
                "SELECT * FROM quarantine_records WHERE manifest_id = ?"
                " ORDER BY id", (manifest_id,),
            )
        ]
        out = _manifest_dict(m)
        out["lines"] = lines
        out["quarantined"] = quarantined
        return out


def get_availability(db, station_code: str) -> dict:
    # 先清扫过期预约/票并释放锁定，保证数量反映最新有效占用
    sweep_expired(db)
    with db.read() as conn:
        _get(conn, "stations", station_code, "站点")
        rows = conn.execute(
            "SELECT code FROM boxes WHERE state = 'AVAILABLE'"
            " AND station_code = ? ORDER BY code",
            (station_code,),
        ).fetchall()
        codes = [r["code"] for r in rows]

        locked_rows = conn.execute(
            "SELECT code FROM boxes WHERE state = 'LOCKED'"
            " AND station_code = ? ORDER BY code",
            (station_code,),
        ).fetchall()
        locked_codes = [r["code"] for r in locked_rows]

        # 维修停用箱不计入可用量，单独列出便于站点核对（按停用登记站归属）
        disabled_rows = conn.execute(
            "SELECT DISTINCT m.box_code FROM repair_work_order_boxes m"
            " JOIN repair_work_orders w ON w.id = m.work_order_id"
            " JOIN boxes b ON b.code = m.box_code"
            " WHERE w.active = 1 AND m.released_at IS NULL"
            " AND b.state = 'DISABLED'"
            " AND (m.station_at_disable = ? OR b.station_code = ?)"
            " ORDER BY m.box_code", (station_code, station_code),
        ).fetchall()
        disabled_codes = [r["box_code"] for r in disabled_rows]

        # 计算“一次普通发运最多可移出多少箱”：在保证所有未签票有效预约
        # 仍可同时兑现的前提下，对本站 AVAILABLE 容量求最大可减量。
        now = datetime.now(timezone.utc)
        all_codes, idx = _station_index(conn)
        supply = _available_supply(conn, all_codes)
        demands = _unsigned_demands(conn, idx, now)
        max_ship = feasibility.max_removable(
            demands, supply, idx[station_code]
        )

        return {
            "station_code": station_code,
            # 旧契约：本站当前可自由使用的箱号与数量（不含签票锁定箱）
            "available_count": len(codes),
            "boxes": codes,
            "available_boxes": codes,
            # 签票锁定
            "locked_count": len(locked_codes),
            "locked_boxes": locked_codes,
            "reserved_count": len(locked_codes),
            "reserved_boxes": locked_codes,
            "free_boxes": codes,
            "stock_count": len(codes) + len(locked_codes),
            "total_in_stock": len(codes) + len(locked_codes),
            # 实际在库（可自由使用 + 已签票锁定）
            "in_stock_count": len(codes) + len(locked_codes),
            # 普通发运容量
            "max_shippable_count": max_ship,
            "shippable_boxes": codes[:max_ship],
            # 维修停用：不计入可用量，单列便于核对
            "disabled_count": len(disabled_codes),
            "disabled_boxes": disabled_codes,
            # 兼容性别名字段
            "free_count": len(codes),
            "shippable_count": max_ship,
            "max_shippable": max_ship,
            "max_manifest_boxes": max_ship,
            "ordinary_shippable_count": max_ship,
            "max_ordinary_shipping": max_ship,
            "ship_available_count": max_ship,
            "max_shippable_boxes": max_ship,
            "shippable_box_count": max_ship,
            "shippable_quantity": max_ship,
            "available_to_ship": max_ship,
            "manifest_capacity": max_ship,
        }


def list_quarantine(db, station_code: Optional[str],
                    status: Optional[str]) -> list[dict]:
    sql = "SELECT * FROM quarantine_records WHERE 1=1"
    params: list[Any] = []
    if station_code:
        sql += " AND found_station = ?"
        params.append(station_code)
    if status:
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY created_at DESC"
    with db.read() as conn:
        return [dict(r) for r in conn.execute(sql, params)]


def list_events(db, station_code: Optional[str],
                manifest_id: Optional[str]) -> list[dict]:
    sql = "SELECT * FROM correction_events WHERE 1=1"
    params: list[Any] = []
    if station_code:
        sql += " AND station_code = ?"
        params.append(station_code)
    if manifest_id:
        sql += " AND manifest_id = ?"
        params.append(manifest_id)
    sql += " ORDER BY id DESC"
    with db.read() as conn:
        return [dict(r) for r in conn.execute(sql, params)]


_BOX_STATE_ALIASES = {
    "ON_LOAN": "LENT",
    "LOANED": "LENT",
    "BORROWED": "LENT",
    "OUT": "LENT",
    "WITH_CUSTOMER": "LENT",
    "RESERVED": "LOCKED",
    "TICKETED": "LOCKED",
    "DISABLE": "DISABLED",
    "DISABLED_FOR_REPAIR": "DISABLED",
    "REPAIR": "DISABLED",
    "MAINTENANCE": "DISABLED",
    "OUT_OF_SERVICE": "DISABLED",
}


def list_boxes(db, state: Optional[str]) -> list[dict]:
    sql = "SELECT code, state, station_code, created_at FROM boxes"
    params: list[Any] = []
    if state:
        canonical = _BOX_STATE_ALIASES.get(state.strip().upper(),
                                           state.strip().upper())
        sql += " WHERE state = ?"
        params.append(canonical)
    sql += " ORDER BY code"
    with db.read() as conn:
        return [dict(r) for r in conn.execute(sql, params)]


def list_stations(db) -> list[dict]:
    with db.read() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT code, name, created_at FROM stations ORDER BY code")]


# ======================================================================
# 客户借箱：预约 -> 签票锁定 -> 整组交付 -> 分批收回
# ======================================================================

def _parse_reservation_input(payload: dict[str, Any]) -> dict[str, Any]:
    reservation_no = pick(
        payload,
        "reservation_no", "reservation_id", "reservation_code",
        "reservation_number", "booking_no", "appointment_no",
        "order_no", "code", "no", "id",
    )
    customer_code = pick(
        payload, "customer_code", "customer_id", "customer_no", "customer"
    )
    box_count = pick(
        payload,
        "box_count", "boxes_count", "num_boxes", "number_of_boxes",
        "box_num", "box_quantity", "quantity", "qty", "count", "boxes",
    )
    stations = extract_station_codes(payload)
    deadline_raw = pick(
        payload,
        "latest_pickup_at", "latest_pickup_time", "latest_pickup",
        "pickup_deadline", "pickup_before", "pickup_limit",
        "deadline", "deadline_at",
        "expires_at", "expire_at", "expiry",
    )

    if reservation_no is None or not str(reservation_no).strip():
        raise bad_request("必须录入预约号 reservation_no")
    if customer_code is None or not str(customer_code).strip():
        raise bad_request("必须录入客户编号 customer_code")

    # boxes 字段也可能直接传箱号数组（长度即箱数），兼容之
    if isinstance(box_count, (list, tuple)):
        box_count = len(box_count)
    try:
        box_count = int(box_count)
    except (TypeError, ValueError):
        raise bad_request("箱数 box_count 必须是正整数")
    if box_count <= 0:
        raise bad_request("箱数 box_count 必须为正整数")

    if not stations:
        raise bad_request("必须提供至少一个客户可去的站点 allowed_stations")
    if len(stations) != len(set(stations)):
        raise bad_request("允许站点列表中存在重复站点")
    if deadline_raw is None:
        raise bad_request("必须提供最晚取箱时间 latest_pickup_at")
    deadline = _parse_dt(deadline_raw)

    return {
        "reservation_no": str(reservation_no).strip(),
        "customer_code": str(customer_code).strip(),
        "box_count": box_count,
        "stations": stations,
        "deadline": deadline,
        "deadline_iso": _iso_dt(deadline),
    }


def _get_reservation_any(conn: sqlite3.Connection, key: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM customer_reservations WHERE id = ?"
        " OR reservation_no = ?",
        (key, key),
    ).fetchone()
    if row is None:
        raise not_found(f"借箱预约 {key} 不存在")
    return row


def _get_ticket_any(conn: sqlite3.Connection, key: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM pickup_tickets WHERE id = ?", (key,)
    ).fetchone()
    if row is not None:
        return row
    r = conn.execute(
        "SELECT id FROM customer_reservations WHERE id = ?"
        " OR reservation_no = ?",
        (key, key),
    ).fetchone()
    if r is not None:
        # 一个预约可能先有作废旧票、再重签新票：优先取当前有效票
        row = conn.execute(
            "SELECT * FROM pickup_tickets WHERE reservation_id = ?"
            " ORDER BY CASE status WHEN 'ISSUED' THEN 0 WHEN 'DELIVERED'"
            " THEN 1 WHEN 'RETURNED' THEN 2 ELSE 3 END, created_at DESC, id DESC"
            " LIMIT 1",
            (r["id"],),
        ).fetchone()
        if row is not None:
            return row
    raise not_found(f"取箱票 {key} 不存在（或该预约尚未签票）")


def _ticket_box_rows(conn: sqlite3.Connection,
                     ticket_id: str) -> list[sqlite3.Row]:
    return list(conn.execute(
        "SELECT * FROM ticket_boxes WHERE ticket_id = ? ORDER BY id",
        (ticket_id,),
    ).fetchall())


def _ticket_dict(conn: sqlite3.Connection, t: sqlite3.Row) -> dict[str, Any]:
    rows = _ticket_box_rows(conn, t["id"])
    codes = [r["box_code"] for r in rows]
    returned = [r for r in rows if r["status"] == "RETURNED"]
    outstanding = [r for r in rows if r["status"] == "DELIVERED"]
    locked = [r for r in rows if r["status"] == "LOCKED"]
    full = bool(rows) and len(returned) == len(rows)
    d = {k: t[k] for k in t.keys()}
    d.update({
        "ticket_id": t["id"],
        "ticket_no": t["id"],
        "pickup_ticket_id": t["id"],
        "pickup_ticket_no": t["id"],
        "box_codes": codes,
        "boxes": codes,
        "box_count": len(codes),
        "returned_boxes": [r["box_code"] for r in returned],
        "outstanding_boxes": [r["box_code"] for r in outstanding],
        "locked_boxes": [r["box_code"] for r in locked],
        "returned_count": len(returned),
        "outstanding_count": len(outstanding),
        "fully_returned": full,
        "closed": full or t["status"] == "RETURNED",
        "return_status": (
            "RETURNED" if full else
            "PARTIAL" if returned else
            "NONE"
        ),
        "box_details": [
            {
                "box_code": r["box_code"],
                "status": r["status"],
                "station_code": r["station_code"],
                "delivered_at": r["delivered_at"],
                "returned_at": r["returned_at"],
                "return_station_code": r["return_station_code"],
                "return_note": r["return_note"],
            }
            for r in rows
        ],
    })
    # 兼容 {"ticket": {...}} 包裹式取值（快照，无自引用环）
    d["ticket"] = dict(d)
    return d


def _reservation_dict(conn: sqlite3.Connection,
                      r: sqlite3.Row) -> dict[str, Any]:
    stations = [
        x["station_code"]
        for x in conn.execute(
            "SELECT station_code FROM reservation_stations"
            " WHERE reservation_id = ? ORDER BY station_code",
            (r["id"],),
        ).fetchall()
    ]
    t = conn.execute(
        "SELECT * FROM pickup_tickets WHERE reservation_id = ?"
        " ORDER BY CASE status WHEN 'ISSUED' THEN 0 WHEN 'DELIVERED' THEN 1"
        " WHEN 'RETURNED' THEN 2 ELSE 3 END, created_at DESC, id DESC"
        " LIMIT 1", (r["id"],)
    ).fetchone()
    active_t = conn.execute(
        "SELECT * FROM pickup_tickets WHERE reservation_id = ?"
        " AND status IN ('ISSUED','DELIVERED','RETURNED')"
        " ORDER BY created_at DESC, id DESC LIMIT 1", (r["id"],)
    ).fetchone()
    d = {k: r[k] for k in r.keys()}
    d["allowed_stations"] = stations
    # 多命名兼容
    d["reservation_id"] = r["id"]
    d["stations"] = stations
    d["station_codes"] = stations
    d["quantity"] = r["box_count"]
    d["boxes_count"] = r["box_count"]
    d["customer"] = r["customer_code"]
    d["code"] = r["reservation_no"]
    d["no"] = r["reservation_no"]
    d["ticketed"] = active_t is not None
    d["signed"] = d["ticketed"]
    d["has_ticket"] = t is not None
    d["has_valid_ticket"] = active_t is not None
    d["ticket_id"] = active_t["id"] if active_t is not None else None
    d["ticket"] = (
        _ticket_dict(conn, active_t) if active_t is not None
        else (_ticket_dict(conn, t) if t is not None else None)
    )
    flag = conn.execute(
        "SELECT * FROM reservation_rebook_flags WHERE reservation_id = ?"
        " AND cleared_at IS NULL", (r["id"],),
    ).fetchone()
    d["needs_rebook"] = flag is not None
    d["rebook"] = dict(flag) if flag is not None else None
    d["voided_ticket_id"] = None
    voiding = conn.execute(
        "SELECT * FROM pickup_ticket_voidings WHERE reservation_id = ?"
        " ORDER BY id DESC LIMIT 1", (r["id"],),
    ).fetchone()
    if voiding is not None:
        d["voided_ticket_id"] = voiding["ticket_id"]
        d["lost_ticket_due_to_disable"] = True
    # 兼容 {"reservation": {...}} 包裹式取值（快照，无自引用环）
    d["reservation"] = dict(d)
    return d


# ---------------- 调度：录入/查询/取消预约 ----------------

def create_reservation(db, payload: dict, actor: str = "dispatch",
                       idem_key: Optional[str] = None) -> dict:
    data = _parse_reservation_input(payload or {})
    with db.tx() as conn:
        replay = _idem_get(conn, idem_key)
        if replay is not None:
            return replay

        no = data["reservation_no"]
        existing = conn.execute(
            "SELECT * FROM customer_reservations WHERE reservation_no = ?",
            (no,),
        ).fetchone()
        if existing is not None:
            # 业务唯一预约号重复录入：与站点/箱号重复一致返回 409，
            # 绝不产生第二条需求。安全重试请使用同一 Idempotency-Key
            # （会在本事务开头直接回放首次响应）。
            raise conflict(
                f"预约号 {no} 已存在（当前状态 {existing['status']}），"
                "不能重复录入；如为网络重试请携带相同 Idempotency-Key"
            )

        # 允许站点必须是已登记站点
        for st_code in data["stations"]:
            _get(conn, "stations", st_code, "站点")

        rid = _new_id("RSV")
        ts = _now()
        conn.execute(
            "INSERT INTO customer_reservations"
            " (id, reservation_no, customer_code, box_count,"
            "  latest_pickup_at, status, created_at, confirmed_at)"
            " VALUES (?,?,?,?,?, 'CONFIRMED', ?,?)",
            (rid, no, data["customer_code"], data["box_count"],
             data["deadline_iso"], ts, ts),
        )
        conn.executemany(
            "INSERT INTO reservation_stations (reservation_id, station_code)"
            " VALUES (?,?)",
            [(rid, s) for s in data["stations"]],
        )

        # 先清扫（若最晚时间已过，本预约会立即 EXPIRED），再做全局可行性
        if not _feasibility_ok(conn):
            raise conflict(
                "预约被拒绝：加入该预约后，无法与所有尚未过期、未取消、"
                "未交付的预约同时兑现——不存在一个允许站点能让本预约一次"
                "取齐且不与其他预约争用箱量。请调整箱数/允许站点或稍后重试"
            )

        row = _get_reservation_any(conn, rid)
        out = _reservation_dict(conn, row)
        if row["status"] == "CONFIRMED":
            for st_code in data["stations"]:
                _log(
                    conn, "RESERVATION_CONFIRMED", actor,
                    f"借箱预约 {no}（客户 {data['customer_code']}，"
                    f"{data['box_count']} 箱，最晚 {data['deadline_iso']}）"
                    "已确认可与现有预约同时兑现；未签票前不承诺具体站点/箱号",
                    station_code=st_code, reservation_id=rid,
                )
            _log(conn, "RESERVATION_CONFIRMED", actor,
                 f"借箱预约 {no} 已确认（调度全量视图）",
                 reservation_id=rid)
        _idem_store(conn, idem_key, out)
        return out


def list_reservations(db, status: Optional[str] = None,
                      customer_code: Optional[str] = None,
                      station_code: Optional[str] = None) -> list[dict]:
    sweep_expired(db)
    sql = "SELECT * FROM customer_reservations r WHERE 1=1"
    params: list[Any] = []
    if status:
        s = status.strip().upper()
        if s in ("ACTIVE", "VALID"):
            sql += " AND r.status = 'CONFIRMED'"
        else:
            sql += " AND r.status = ?"
            params.append(s)
    if customer_code:
        sql += " AND r.customer_code = ?"
        params.append(customer_code)
    if station_code:
        sql += (
            " AND EXISTS (SELECT 1 FROM reservation_stations rs"
            " WHERE rs.reservation_id = r.id AND rs.station_code = ?)"
        )
        params.append(station_code)
    sql += " ORDER BY r.created_at DESC, r.id DESC"
    with db.read() as conn:
        rows = conn.execute(sql, params).fetchall()
        return [_reservation_dict(conn, r) for r in rows]


def get_reservation(db, key: str,
                    station_code: Optional[str] = None) -> dict:
    sweep_expired(db)
    with db.read() as conn:
        r = _get_reservation_any(conn, key)
        if station_code is not None:
            related = conn.execute(
                "SELECT 1 FROM reservation_stations WHERE reservation_id = ?"
                " AND station_code = ?",
                (r["id"], station_code),
            ).fetchone()
            ticket = conn.execute(
                "SELECT 1 FROM pickup_tickets WHERE reservation_id = ?"
                " AND station_code = ?",
                (r["id"], station_code),
            ).fetchone()
            if related is None and ticket is None:
                raise forbidden("该预约不属于本站可服务的预约范围")
        return _reservation_dict(conn, r)


def cancel_reservation(db, key: str, actor: str = "dispatch",
                       reason: Optional[str] = None,
                       idem_key: Optional[str] = None) -> dict:
    with db.tx() as conn:
        replay = _idem_get(conn, idem_key)
        if replay is not None:
            return replay

        _expire_due(conn)
        r = _get_reservation_any(conn, key)
        if r["status"] == "CANCELLED":
            raise conflict(
                f"预约 {r['reservation_no']} 已取消，不能重复取消"
            )
        if r["status"] == "EXPIRED":
            raise conflict(
                f"预约 {r['reservation_no']} 已过最晚取箱时间失效，"
                "占用已释放，无需再取消"
            )
        if r["status"] == "DELIVERED":
            raise conflict(
                f"预约 {r['reservation_no']} 已交付，不能取消；"
                "已交付的箱不受原最晚期限影响，归还请走取箱票分批收回"
            )

        rid = r["id"]
        ts = _now()
        ticket = conn.execute(
            "SELECT * FROM pickup_tickets WHERE reservation_id = ?"
            " AND status IN ('ISSUED','DELIVERED','RETURNED')", (rid,)
        ).fetchone()
        released: list[str] = []
        if ticket is not None and ticket["status"] == "ISSUED":
            for tb in conn.execute(
                "SELECT * FROM ticket_boxes WHERE ticket_id = ?"
                " AND status = 'LOCKED'",
                (ticket["id"],),
            ).fetchall():
                _transition_box(conn, tb["box_code"], "LOCKED",
                                "AVAILABLE", tb["station_code"])
                conn.execute(
                    "UPDATE ticket_boxes SET status = 'RELEASED'"
                    " WHERE id = ? AND status = 'LOCKED'",
                    (tb["id"],),
                )
                released.append(tb["box_code"])
            conn.execute(
                "UPDATE pickup_tickets SET status = 'CANCELLED',"
                " cancelled_at = ? WHERE id = ? AND status = 'ISSUED'",
                (ts, ticket["id"]),
            )
            _log(conn, "PICKUP_TICKET_CANCELLED", actor,
                 f"预约取消，取箱票 {ticket['id']} 一并取消，锁定箱 "
                 f"{released} 释放回 {ticket['station_code']} 可用库存"
                 + (f"；原因：{reason}" if reason else ""),
                 station_code=ticket["station_code"],
                 reason=reason, reservation_id=rid, ticket_id=ticket["id"])

        conn.execute(
            "UPDATE customer_reservations SET status = 'CANCELLED',"
            " cancelled_at = ?, cancel_reason = ? WHERE id = ?",
            (ts, reason, rid),
        )
        # 取消后清除“待改约”标记：预约已不再有效，不再需要改约
        conn.execute(
            "UPDATE reservation_rebook_flags SET cleared_at = ?,"
            " cleared_reason = '预约已取消' WHERE reservation_id = ?"
            " AND cleared_at IS NULL", (ts, rid),
        )
        for st in conn.execute(
            "SELECT station_code FROM reservation_stations"
            " WHERE reservation_id = ?", (rid,)
        ).fetchall():
            _log(conn, "RESERVATION_CANCELLED", actor,
                 f"借箱预约 {r['reservation_no']} 被调度取消，占用已释放"
                 + (f"；原因：{reason}" if reason else ""),
                 station_code=st["station_code"], reason=reason,
                 reservation_id=rid)

        out = _reservation_dict(conn, _get_reservation_any(conn, rid))
        out["ok"] = True
        out["released_boxes"] = released
        out["message"] = (
            f"预约 {r['reservation_no']} 已取消，释放 {len(released)} 只锁定箱"
        )
        _idem_store(conn, idem_key, out)
        return out


# ---------------- 站点：签发取箱票 ----------------

def issue_ticket(db, key: str, payload: Optional[dict], actor: str,
                 station_code: str, idem_key: Optional[str] = None,
                 body_station: Optional[str] = None) -> dict:
    payload = payload or {}
    requested = extract_box_codes(payload)
    note = pick(payload, "note", "remark")
    # 调度端代调用时可在 body 里指定站点；站点端以鉴权头为准
    acting_station = station_code or body_station
    if not acting_station:
        raise unauthorized("缺少 X-Station-Code 站点身份")

    with db.tx() as conn:
        replay = _idem_get(conn, idem_key)
        if replay is not None:
            return replay

        _expire_due(conn)
        r = _get_reservation_any(conn, key)
        rid = r["id"]

        allowed = [
            x["station_code"]
            for x in conn.execute(
                "SELECT station_code FROM reservation_stations"
                " WHERE reservation_id = ?", (rid,)
            ).fetchall()
        ]
        if acting_station not in allowed:
            raise forbidden(
                f"站点 {acting_station} 不是预约 {r['reservation_no']} "
                "客户可去的站点，无权为其签发取箱票"
            )

        if r["status"] == "CANCELLED":
            raise conflict("预约已取消，不能签发取箱票")
        if r["status"] == "EXPIRED":
            raise conflict("预约已过最晚取箱时间失效，不能签发取箱票")
        if r["status"] == "DELIVERED":
            raise conflict("预约已交付，取箱票已签发并交付，不能重复签票")
        rebook_flag = conn.execute(
            "SELECT 1 FROM reservation_rebook_flags WHERE reservation_id = ?"
            " AND cleared_at IS NULL", (rid,),
        ).fetchone()
        if rebook_flag is not None:
            raise conflict(
                f"预约 {r['reservation_no']} 处于待改约状态（可用量不足），"
                "需先由调度在原期限内恢复后才能重新签票"
            )

        old_ticket = conn.execute(
            "SELECT * FROM pickup_tickets WHERE reservation_id = ?"
            " AND status IN ('ISSUED','DELIVERED','RETURNED')", (rid,),
        ).fetchone()
        if old_ticket is not None:
            raise conflict(
                f"预约 {r['reservation_no']} 已签发有效取箱票 "
                f"{old_ticket['id']}（{old_ticket['status']}），"
                "不能重复签发或重复锁定箱号"
            )
        # 因维修停用整票作废后重签：必须使用新票号（_new_id 每次新生成），
        # 旧票记录保留但其状态为 CANCELLED，绝不复活。
        lost_voiding = conn.execute(
            "SELECT * FROM pickup_ticket_voidings WHERE reservation_id = ?"
            " ORDER BY id DESC LIMIT 1", (rid,),
        ).fetchone()

        need = int(r["box_count"])
        if requested:
            if len(requested) != len(set(requested)):
                raise bad_request("签票箱号列表中存在重复箱号")
            if len(requested) != need:
                raise bad_request(
                    f"预约要求一次取齐 {need} 箱，本次指定了 "
                    f"{len(requested)} 个箱号，必须恰好锁定整组 {need} 箱"
                )
            codes = requested
            for code in codes:
                box = conn.execute(
                    "SELECT * FROM boxes WHERE code = ?", (code,)
                ).fetchone()
                if box is None:
                    raise bad_request(f"箱 {code} 未登记，不能签票锁定")
                if box["state"] != "AVAILABLE" \
                        or box["station_code"] != acting_station:
                    raise conflict(
                        f"箱 {code} 当前不是 {acting_station} 的在库可用箱"
                        f"（状态 {box['state']}，位置 {box['station_code']}），"
                        "不能锁定到本取箱票"
                    )
        else:
            rows = conn.execute(
                "SELECT code FROM boxes WHERE state = 'AVAILABLE'"
                " AND station_code = ? ORDER BY code LIMIT ?",
                (acting_station, need),
            ).fetchall()
            if len(rows) < need:
                raise conflict(
                    f"{acting_station} 当前可用箱不足 {need} 箱，"
                    "无法为该预约一次签齐；签票未成功，预约仍然有效、未签票"
                )
            codes = [x["code"] for x in rows]

        ticket_id = _new_id("PT")
        ts = _now()
        conn.execute(
            "INSERT INTO pickup_tickets"
            " (id, reservation_id, station_code, status, idempotency_key,"
            "  note, created_at) VALUES (?,?,?, 'ISSUED', ?,?,?)",
            (ticket_id, rid, acting_station, idem_key, note, ts),
        )
        for code in codes:
            conn.execute(
                "INSERT INTO ticket_boxes"
                " (ticket_id, reservation_id, box_code, station_code,"
                "  status, created_at) VALUES (?,?,?,?, 'LOCKED', ?)",
                (ticket_id, rid, code, acting_station, ts),
            )
            # 条件迁移硬保证同一箱不会被两张票锁定
            _transition_box(conn, code, "AVAILABLE", "LOCKED",
                            acting_station)

        # 签票后：这组箱已 LOCKED 离开 AVAILABLE supply，本预约也因存在
        # ISSUED 票而退出 demands；校验其余预约仍可同时兑现。
        if not _feasibility_ok(conn):
            raise conflict(
                "签票被拒绝：锁定这组箱后，其他有效预约将无法同时兑现。"
                "本次签票整体撤销，预约仍保持有效且未签票，可改选箱号/"
                "站点后重试"
            )

        _log(conn, "PICKUP_TICKET_ISSUED", actor,
             f"为预约 {r['reservation_no']} 签发取箱票 {ticket_id}，"
             f"锁定 {acting_station} 整组箱 {codes}，客户须到该站整组扫描"
             "交付",
             station_code=acting_station, reservation_id=rid,
             ticket_id=ticket_id)

        t = conn.execute(
            "SELECT * FROM pickup_tickets WHERE id = ?", (ticket_id,)
        ).fetchone()
        out = _ticket_dict(conn, t)
        out["reservation_no"] = r["reservation_no"]
        out["customer_code"] = r["customer_code"]
        out["latest_pickup_at"] = r["latest_pickup_at"]
        if lost_voiding is not None:
            out["reissued_after_void"] = True
            out["previous_voided_ticket_id"] = lost_voiding["ticket_id"]
        _idem_store(conn, idem_key, out)
        return out


def deliver_ticket(db, key: str, payload: Optional[dict], actor: str,
                   station_code: Optional[str],
                   idem_key: Optional[str] = None) -> dict:
    payload = payload or {}
    codes = extract_box_codes(payload)
    note = pick(payload, "note")
    with db.tx() as conn:
        replay = _idem_get(conn, idem_key)
        if replay is not None:
            return replay

        _expire_due(conn)
        t = _get_ticket_any(conn, key)
        tid = t["id"]

        # 失票重签后必须凭**新票号**交付：不接受只报预约号，也不接受旧票。
        # 若 key 不是本票票号而是预约号/预约 id，且该预约存在作废票记录，
        # 则拒绝，要求指明当前有效新票号。
        key_is_ticket_id = conn.execute(
            "SELECT 1 FROM pickup_tickets WHERE id = ?", (key,)
        ).fetchone() is not None
        if not key_is_ticket_id:
            prior_void = conn.execute(
                "SELECT 1 FROM pickup_ticket_voidings WHERE reservation_id = ?",
                (t["reservation_id"],),
            ).fetchone()
            if prior_void is not None:
                raise conflict(
                    f"预约 {t['reservation_id']} 的原取箱票已因维修停用作废，"
                    f"交付必须使用重签后的新票号（当前有效票 {tid}），"
                    "不能只报预约号或凭旧票交付"
                )

        if station_code is not None and t["station_code"] != station_code:
            raise forbidden(
                f"取箱票 {tid} 的签票/取箱站是 {t['station_code']}，"
                f"{station_code} 不是到错站就是无权交付；不得出库"
            )

        if t["status"] == "EXPIRED":
            raise conflict("取箱票已超过最晚取箱时间失效，不能交付")
        if t["status"] == "CANCELLED":
            raise conflict("取箱票已随预约取消，不能交付")
        if t["status"] in ("DELIVERED", "RETURNED"):
            raise conflict(f"取箱票已交付（{t['status']}），不能重复交付出库")

        # 此时 status 必须为 ISSUED
        rows = _ticket_box_rows(conn, tid)
        expected = [r["box_code"] for r in rows]
        if not codes:
            raise bad_request(
                f"必须扫描整组 {len(expected)} 个箱号才能交付，本次未扫到任何箱"
            )
        if len(codes) != len(set(codes)):
            raise bad_request("交付扫描中存在重复箱号")

        scan_set, expected_set = set(codes), set(expected)
        if scan_set != expected_set:
            extra = sorted(scan_set - expected_set)
            missing = sorted(expected_set - scan_set)
            raise bad_request(
                "扫描箱号与有效取箱票的整组箱不一致，不得出库："
                + (f"扫错/票外箱 {extra}；" if extra else "")
                + (f"少扫 {missing}" if missing else "")
            )

        ts = _now()
        rid = t["reservation_id"]
        for code in codes:
            _transition_box(conn, code, "LOCKED", "LENT", None)
            conn.execute(
                "UPDATE ticket_boxes SET status = 'DELIVERED',"
                " delivered_at = ? WHERE ticket_id = ? AND box_code = ?"
                " AND status = 'LOCKED'",
                (ts, tid, code),
            )
            _log(conn, "BOX_LENT_DELIVERED", actor,
                 f"凭取箱票 {tid} 整组扫描交付，箱出库借予客户",
                 station_code=t["station_code"], box_code=code,
                 reservation_id=rid, ticket_id=tid)

        conn.execute(
            "UPDATE pickup_tickets SET status = 'DELIVERED',"
            " delivered_at = ?, note = COALESCE(?, note) WHERE id = ?",
            (ts, note, tid),
        )
        conn.execute(
            "UPDATE customer_reservations SET status = 'DELIVERED',"
            " delivered_at = ? WHERE id = ? AND status = 'CONFIRMED'",
            (ts, rid),
        )
        _log(conn, "PICKUP_TICKET_DELIVERED", actor,
             f"取箱票 {tid} 整组 {len(codes)} 箱扫描无误，交付出库；"
             "已交付箱不受最晚取箱时间影响，可任站分批收回",
             station_code=t["station_code"], reservation_id=rid,
             ticket_id=tid)

        t2 = conn.execute(
            "SELECT * FROM pickup_tickets WHERE id = ?", (tid,)
        ).fetchone()
        out = _ticket_dict(conn, t2)
        out["ok"] = True
        out["delivered"] = codes
        out["message"] = f"取箱票 {tid} 整组交付完成，共 {len(codes)} 箱"
        _idem_store(conn, idem_key, out)
        return out


# ---------------- 任一站：按原票分批收回 ----------------

def return_ticket_boxes(db, key: str, payload: Optional[dict], actor: str,
                        station_code: str,
                        idem_key: Optional[str] = None) -> dict:
    payload = payload or {}
    codes = extract_box_codes(payload)
    note = pick(payload, "note", "reason")
    if not station_code:
        raise unauthorized("缺少 X-Station-Code 站点身份")

    with db.tx() as conn:
        replay = _idem_get(conn, idem_key)
        if replay is not None:
            return replay

        # 不做过期清扫拦截：已交付票不受最晚期限影响。
        _get(conn, "stations", station_code, "站点")
        t = _get_ticket_any(conn, key)
        tid = t["id"]
        rid = t["reservation_id"]

        if t["status"] == "RETURNED":
            raise conflict(
                f"取箱票 {tid} 的箱已全部归还结清；重复提交不会再次入库"
            )
        if t["status"] != "DELIVERED":
            raise conflict(
                f"取箱票当前状态 {t['status']}，只有已交付（DELIVERED）"
                "的票才能办理客户还箱"
            )
        if not codes:
            raise bad_request("本次收回必须扫描至少一个箱号")
        if len(codes) != len(set(codes)):
            raise bad_request("还箱扫描中存在重复箱号")

        ts = _now()
        returned: list[str] = []
        for code in codes:
            tb = conn.execute(
                "SELECT * FROM ticket_boxes WHERE ticket_id = ?"
                " AND box_code = ?",
                (tid, code),
            ).fetchone()
            if tb is None:
                raise bad_request(
                    f"箱 {code} 不在原取箱票 {tid} 上，不能按该票收回；"
                    "票外实物请走既有隔离流程"
                )
            if tb["status"] == "RETURNED":
                # 关键防重：以“本票行项是否已还”为准，而不是只看箱当前状态。
                # 即便该箱归还后又被别的票重新借出（当前可能再次为 LENT），
                # 旧票重扫也在这里被挡，绝不会把新借的箱算成旧票退回。
                raise conflict(
                    f"箱 {code} 已凭取箱票 {tid} 收回并入库，重复提交被拒绝："
                    "不会重复入库存，也不会影响该箱日后重新借出的新票"
                )
            if tb["status"] != "DELIVERED":
                raise conflict(
                    f"箱 {code} 在该票上的状态为 {tb['status']}，"
                    "并非已交付未还，不能收回"
                )

            # 条件迁移兜底：只有当前确实 LENT 在外的箱才能收回本站。
            # 维修停用箱仍按实物归还登记去向，但保持停用，不提前变成可用。
            box_now = conn.execute(
                "SELECT * FROM boxes WHERE code = ?", (code,)
            ).fetchone()
            disabled = box_now is not None and box_now["state"] == "DISABLED"
            if not disabled:
                _transition_box(conn, code, "LENT", "AVAILABLE", station_code)
            else:
                conn.execute(
                    "UPDATE boxes SET station_code = ? WHERE code = ?"
                    " AND state = 'DISABLED'", (station_code, code),
                )
            conn.execute(
                "UPDATE ticket_boxes SET status = 'RETURNED',"
                " returned_at = ?, return_station_code = ?, return_note = ?"
                " WHERE id = ? AND status = 'DELIVERED'",
                (ts, station_code, note, tb["id"]),
            )
            returned.append(code)
            if disabled:
                _log(conn, "BOX_RETURNED_WHILE_DISABLED", actor,
                     f"按原取箱票 {tid} 收回维修停用箱 {code}，登记实物归还"
                     f"至 {station_code}；箱仍保持停用，验收合格前不恢复可用",
                     station_code=station_code, box_code=code,
                     reservation_id=rid, ticket_id=tid)
            else:
                _log(conn, "BOX_RETURNED_FROM_CUSTOMER", actor,
                     f"按原取箱票 {tid} 分批收回箱 {code}，实收并恢复 "
                     f"{station_code} 可用库存",
                     station_code=station_code, box_code=code,
                     reservation_id=rid, ticket_id=tid)

        remaining = conn.execute(
            "SELECT COUNT(*) AS n FROM ticket_boxes WHERE ticket_id = ?"
            " AND status = 'DELIVERED'",
            (tid,),
        ).fetchone()["n"]
        closed = int(remaining) == 0
        if closed:
            conn.execute(
                "UPDATE pickup_tickets SET status = 'RETURNED',"
                " closed_at = ? WHERE id = ? AND status = 'DELIVERED'",
                (ts, tid),
            )
            _log(conn, "PICKUP_TICKET_RETURNED", actor,
                 f"取箱票 {tid} 全部箱已分批收回，票结清",
                 station_code=station_code, reservation_id=rid,
                 ticket_id=tid)

        t2 = conn.execute(
            "SELECT * FROM pickup_tickets WHERE id = ?", (tid,)
        ).fetchone()
        out = _ticket_dict(conn, t2)
        out["ok"] = True
        out["returned"] = returned
        out["return_station_code"] = station_code
        out["ticket_status"] = t2["status"]
        out["message"] = (
            f"凭票 {tid} 收回 {len(returned)} 箱并入 {station_code} 库存"
            + ("；该票已全部结清" if closed else "")
        )
        _idem_store(conn, idem_key, out)
        return out


def list_tickets(db, station_code: Optional[str] = None,
                 status: Optional[str] = None) -> list[dict]:
    sweep_expired(db)
    sql = "SELECT * FROM pickup_tickets t WHERE 1=1"
    params: list[Any] = []
    if station_code:
        sql += " AND t.station_code = ?"
        params.append(station_code)
    if status:
        sql += " AND t.status = ?"
        params.append(status.strip().upper())
    sql += " ORDER BY t.created_at DESC"
    with db.read() as conn:
        return [_ticket_dict(conn, t)
                for t in conn.execute(sql, params).fetchall()]


def get_ticket(db, key: str, station_code: Optional[str] = None) -> dict:
    sweep_expired(db)
    with db.read() as conn:
        t = _get_ticket_any(conn, key)
        out = _ticket_dict(conn, t)
        r = conn.execute(
            "SELECT reservation_no, customer_code, latest_pickup_at"
            " FROM customer_reservations WHERE id = ?",
            (t["reservation_id"],),
        ).fetchone()
        if r is not None:
            out["reservation_no"] = r["reservation_no"]
            out["customer_code"] = r["customer_code"]
            out["latest_pickup_at"] = r["latest_pickup_at"]
        # 任一站都可能办理还箱，故默认不按站隔离读；仅在显式要求时校验
        if station_code is not None and t["station_code"] != station_code:
            out["viewer_is_issue_station"] = False
        else:
            out["viewer_is_issue_station"] = True
        return out
