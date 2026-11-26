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

from .errors import bad_request, conflict, forbidden, not_found
from .schemas import (
    BoxIn,
    CrossConfirmIn,
    ManifestIn,
    OpeningIn,
    ReturnConfirmIn,
    StationIn,
    SupplementIn,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12].upper()}"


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
) -> None:
    conn.execute(
        """INSERT INTO correction_events
           (event_type, box_code, manifest_id, station_code, actor, reason,
            detail, created_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (event_type, box_code, manifest_id, station_code, actor, reason,
         detail, _now()),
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

        # 1) 箱单内的扫描：实收，在接收站恢复可用
        for scan in data.scans:
            if scan.box_code in lines:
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

        # 3) 箱单上未扫到的：缺箱待查，箱状态 IN_TRANSIT -> MISSING
        for code, line in lines.items():
            if code not in set(scan_codes):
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
            _transition_box(conn, scan.box_code, "MISSING",
                            "AVAILABLE", station_code)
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
        # 账面：缺箱 -> 退回发送站并恢复发送站可用
        _transition_box(conn, data.box_code, "MISSING",
                        "AVAILABLE", m["from_station"])
        conn.execute(
            "UPDATE manifest_lines SET status = 'RESOLVED_MISSING',"
            " resolved_at = ? WHERE manifest_id = ? AND box_code = ?",
            (_now(), data.manifest_id, data.box_code),
        )
        _log(conn, "BOX_RETURN_CONFIRMED", actor,
             f"调度确认实物退回发送站 {m['from_station']} 并恢复其可用。"
             f"理由：{data.reason}",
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
        # 一次跨单确认：结清原缺箱 + 入当前站可用（原子完成）
        _transition_box(conn, q["box_code"], "MISSING",
                        "AVAILABLE", found_station)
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
            f"{data.source_manifest_id} 的缺箱，跨单结清并释放入本站可用。"
            f"理由：{data.reason}"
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
    with db.read() as conn:
        _get(conn, "stations", station_code, "站点")
        rows = conn.execute(
            "SELECT code FROM boxes WHERE state = 'AVAILABLE'"
            " AND station_code = ? ORDER BY code",
            (station_code,),
        ).fetchall()
        return {
            "station_code": station_code,
            "available_count": len(rows),
            "boxes": [r["code"] for r in rows],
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


def list_boxes(db, state: Optional[str]) -> list[dict]:
    sql = "SELECT code, state, station_code, created_at FROM boxes"
    params: list[Any] = []
    if state:
        sql += " WHERE state = ?"
        params.append(state)
    sql += " ORDER BY code"
    with db.read() as conn:
        return [dict(r) for r in conn.execute(sql, params)]


def list_stations(db) -> list[dict]:
    with db.read() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT code, name, created_at FROM stations ORDER BY code")]
