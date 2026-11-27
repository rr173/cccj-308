"""周转箱维修停用工单。

语义摘要
--------
* 调度按**工单号**登记一批已登记箱号与原因。停用跟着箱走：在库、锁票、
  在途、待查、已借出的箱都能登记停用，登记不会因为会挤掉预约而被拒绝。
* 停用箱（``boxes.state='DISABLED'``）不计入可用量，不能签票、交付或普通
  发运。原发运的实收/差异处理与借箱票归还是**实物去向**记录，照常登记，
  不把停用当成丢箱，也不当成提前归还。
* 工单**逐箱**验收：只有实物已确认在站、且该箱未锁票/未借出时，本站才能
  按工单 + 箱号登记验收合格。同一只箱可同时涉及多张工单；清掉一张工单不能
  替其他工单放行。全部工单都已验收的在站箱才重新可用。
* 隔离扫描本身不是“确认在站”的依据。
* 尚未交付的取箱票只要包含本次停用箱就整票作废（保留原票记录、解除同票
  其他箱的锁定）；不涉及停用箱的有效票保持不变。
* 对仍有效、已无有效票的已确认预约（含因此失票的预约）按（首次确认时间，
  预约号升序）逐个尝试保留：能与其他已保留预约同时兑现的保留，否则标记为
  “待改约”并退出可用量占用。调度可在原取箱期限内恢复待改约预约，但恢复
  本身要重新通过全局可行性，不能挤掉其他确认预约。恢复供给不自动恢复预约，
  也不复活旧票。
* 工单登记、验收重试不重复生效；所有写操作走统一进程锁 + ``BEGIN IMMEDIATE``，
  与签票/交付/到站等操作串行，重启后仍生效。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

from . import feasibility
from .errors import bad_request, conflict, forbidden, not_found
from .schemas import extract_box_codes, normalize_str_list, pick
from .services import (
    _available_supply,
    _expire_due,
    _log,
    _new_id,
    _now,
    _parse_dt,
    _transition_box,
    _get_reservation_any,
)


# ---------------- 基础查询 ----------------

_DISABLEABLE_STATES = ("AVAILABLE", "LOCKED", "IN_TRANSIT", "MISSING", "LENT")


def _box_row(conn: sqlite3.Connection, box_code: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM boxes WHERE code = ?", (box_code,)
    ).fetchone()
    if row is None:
        raise bad_request(f"箱 {box_code} 未登记，不能登记维修停用")
    return row


def _get_work_order(conn: sqlite3.Connection, key: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM repair_work_orders WHERE id = ? OR work_order_no = ?",
        (key, key),
    ).fetchone()
    if row is None:
        raise not_found(f"维修停用工单 {key} 不存在")
    return row


def _active_disable_markers(
    conn: sqlite3.Connection, box_codes: Optional[list[str]] = None
) -> dict[str, list[dict[str, Any]]]:
    """每只箱当前仍生效（未验收）的工单标记。"""
    sql = (
        "SELECT m.box_code, m.state_at_disable, m.station_at_disable,"
        "       m.registered_at, m.released_at, m.acceptance_station,"
        "       w.id AS work_order_id, w.work_order_no, w.reason,"
        "       w.status AS work_order_status, w.active AS work_order_active"
        "  FROM repair_work_order_boxes m"
        "  JOIN repair_work_orders w ON w.id = m.work_order_id"
        " WHERE m.released_at IS NULL"
    )
    params: list[Any] = []
    if box_codes is not None:
        if not box_codes:
            return {}
        sql += " AND m.box_code IN (%s)" % ",".join("?" * len(box_codes))
        params.extend(box_codes)
    sql += " ORDER BY m.id"
    out: dict[str, list[dict[str, Any]]] = {}
    for r in conn.execute(sql, params).fetchall():
        out.setdefault(r["box_code"], []).append({
            "work_order_id": r["work_order_id"],
            "work_order_no": r["work_order_no"],
            "reason": r["reason"],
            "state_at_disable": r["state_at_disable"],
            "station_at_disable": r["station_at_disable"],
            "registered_at": r["registered_at"],
        })
    return out


def _box_out(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    markers = _active_disable_markers(conn, [row["code"]]).get(row["code"], [])
    return {
        "code": row["code"],
        "state": row["state"],
        "station_code": row["station_code"],
        "created_at": row["created_at"],
        "disabled": bool(markers),
        "repair_work_orders": markers,
    }


def _display_location(conn: sqlite3.Connection, box_code: str,
                      state: str, station_code: Optional[str]) -> dict[str, Any]:
    """当前去向（账实分开）：借出/停用借出按票显示，在途/待查按箱单显示。"""
    out: dict[str, Any] = {
        "state": state,
        "station_code": station_code,
        "description": None,
    }
    ticket_box = conn.execute(
        "SELECT tb.*, t.station_code AS issue_station,"
        "       t.status AS ticket_status, t.id AS ticket_id"
        "  FROM ticket_boxes tb"
        "  JOIN pickup_tickets t ON t.id = tb.ticket_id"
        " WHERE tb.box_code = ? AND tb.status IN ('LOCKED', 'DELIVERED')"
        " ORDER BY tb.id DESC LIMIT 1",
        (box_code,),
    ).fetchone()
    if ticket_box is not None:
        out["ticket_id"] = ticket_box["ticket_id"]
        out["ticket_status"] = ticket_box["ticket_status"]
        out["ticket_box_status"] = ticket_box["status"]
        out["issue_station"] = ticket_box["issue_station"]
        if ticket_box["status"] == "LOCKED":
            out["description"] = (
                f"锁定在 {ticket_box['issue_station']}，取箱票 "
                f"{ticket_box['ticket_id']} 尚未交付"
            )
            out["holding_station"] = ticket_box["issue_station"]
        else:
            out["description"] = (
                f"已交付借出（取箱票 {ticket_box['ticket_id']}），尚未归还"
            )
            out["holding_station"] = None
        return out
    if state in ("IN_TRANSIT", "MISSING"):
        line = conn.execute(
            "SELECT ml.manifest_id, ml.status, m.from_station, m.to_station"
            "  FROM manifest_lines ml"
            "  JOIN manifests m ON m.id = ml.manifest_id"
            " WHERE ml.box_code = ?"
            " ORDER BY ml.id DESC LIMIT 1",
            (box_code,),
        ).fetchone()
        if line is not None:
            out["manifest_id"] = line["manifest_id"]
            out["manifest_line_status"] = line["status"]
            out["from_station"] = line["from_station"]
            out["to_station"] = line["to_station"]
            out["description"] = (
                f"随箱单 {line['manifest_id']} 自 {line['from_station']} 发往 "
                f"{line['to_station']}，当前"
                + ("在途" if state == "IN_TRANSIT" else "缺箱待查")
            )
            return out
    if state == "DISABLED":
        if station_code:
            out["description"] = (
                f"维修停用中，实物登记在 {station_code}（验收合格前不可用）"
            )
            out["holding_station"] = station_code
        else:
            out["description"] = "维修停用中（实物位置待确认）"
    elif state == "AVAILABLE":
        out["description"] = f"在 {station_code} 在库可用"
        out["holding_station"] = station_code
    return out


def _order_boxes(conn: sqlite3.Connection, work_order_id: str,
                 station_code: Optional[str] = None) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM repair_work_order_boxes WHERE work_order_id = ?"
        " ORDER BY id", (work_order_id,),
    ).fetchall()
    out = []
    for r in rows:
        box = conn.execute(
            "SELECT * FROM boxes WHERE code = ?", (r["box_code"],)
        ).fetchone()
        item = {
            "box_code": r["box_code"],
            "released": r["released_at"] is not None,
            "released_at": r["released_at"],
            "acceptance_station": r["acceptance_station"],
            "state_at_disable": r["state_at_disable"],
            "station_at_disable": r["station_at_disable"],
            "registered_at": r["registered_at"],
            "current_state": box["state"] if box is not None else None,
            "current_station": box["station_code"] if box is not None else None,
        }
        if station_code is not None:
            # 站点视角只保留与本站有关的箱
            related = (
                r["station_at_disable"] == station_code
                or r["acceptance_station"] == station_code
                or (box is not None and box["station_code"] == station_code)
            )
            if not related:
                continue
        out.append(item)
    return out


def _order_dict(conn: sqlite3.Connection, w: sqlite3.Row,
                include_details: bool = True,
                station_code: Optional[str] = None) -> dict[str, Any]:
    boxes = _order_boxes(conn, w["id"], station_code)
    pending = [b for b in boxes if not b["released"]]
    d = {
        "id": w["id"],
        "work_order_id": w["id"],
        "work_order_no": w["work_order_no"],
        "reason": w["reason"],
        "status": w["status"],
        "active": bool(w["active"]),
        "actor": w["actor"],
        "created_at": w["created_at"],
        "cleared_at": w["cleared_at"],
        "cleared_reason": w["cleared_reason"],
        "box_codes": [b["box_code"] for b in boxes],
        "pending_boxes": [b["box_code"] for b in pending],
        "accepted_boxes": [b["box_code"] for b in boxes if b["released"]],
        "box_count": len(boxes),
        "pending_count": len(pending),
        "accepted_count": len(boxes) - len(pending),
    }
    if station_code is not None:
        d["station_scoped"] = True
    if include_details:
        d["boxes"] = boxes
        affected = _affected_reservations_for_order(conn, w["id"])
        if station_code is not None:
            affected = _filter_reservations_for_station(
                conn, affected, station_code)
        d["affected_reservations"] = affected
    return d


# ---------------- 停用 / 预约处理 ----------------

def _disable_box(conn: sqlite3.Connection, box_code: str,
                 reason: str) -> None:
    """把任意状态的在册箱转为 DISABLED（保留原站供日后验收）。"""
    row = _box_row(conn, box_code)
    if row["state"] == "DISABLED":
        # 已因别的工单停用：停用状态继续，不重复迁移
        return
    if row["state"] not in _DISABLEABLE_STATES:
        raise conflict(
            f"箱 {box_code} 当前状态 {row['state']} 不能登记维修停用"
        )
    _transition_box(conn, box_code, row["state"], "DISABLED",
                    row["station_code"])


def _active_ticket_for_box(conn: sqlite3.Connection,
                           box_code: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM ticket_boxes WHERE box_code = ?"
        " AND status IN ('LOCKED', 'DELIVERED') ORDER BY id DESC LIMIT 1",
        (box_code,),
    ).fetchone()


def _void_ticket(conn: sqlite3.Connection, ticket: sqlite3.Row,
                 work_order: sqlite3.Row, affected: list[str],
                 actor: str, reason: str) -> dict[str, Any]:
    """整票作废：保留原票记录，解除同票其他箱锁定；停用箱保持停用。"""
    tid = ticket["id"]
    ts = _now()
    released: list[str] = []
    for tb in conn.execute(
        "SELECT * FROM ticket_boxes WHERE ticket_id = ? AND status = 'LOCKED'",
        (tid,),
    ).fetchall():
        if tb["box_code"] in affected:
            # 停用箱保持停用；票行项标记为 RELEASED（不交付）
            conn.execute(
                "UPDATE ticket_boxes SET status = 'RELEASED' WHERE id = ?"
                " AND status = 'LOCKED'", (tb["id"],),
            )
            continue
        _transition_box(conn, tb["box_code"], "LOCKED", "AVAILABLE",
                        tb["station_code"])
        conn.execute(
            "UPDATE ticket_boxes SET status = 'RELEASED' WHERE id = ?"
            " AND status = 'LOCKED'", (tb["id"],),
        )
        released.append(tb["box_code"])
        _log(conn, "BOX_UNLOCKED_BY_DISABLE", actor,
             f"取箱票 {tid} 因含维修停用箱而整票作废，箱 {tb['box_code']} "
             f"解除锁定并回到 {tb['station_code']} 可用库存",
             station_code=tb["station_code"], box_code=tb["box_code"],
             reservation_id=ticket["reservation_id"], ticket_id=tid,
             work_order_id=work_order["id"])

    conn.execute(
        "UPDATE pickup_tickets SET status = 'CANCELLED', cancelled_at = ?"
        " WHERE id = ? AND status = 'ISSUED'",
        (ts, tid),
    )
    conn.execute(
        "INSERT OR IGNORE INTO pickup_ticket_voidings"
        " (ticket_id, reservation_id, work_order_id, affected_boxes, reason,"
        "  created_at) VALUES (?,?,?,?,?,?)",
        (tid, ticket["reservation_id"], work_order["id"],
         json.dumps(sorted(affected), ensure_ascii=False),
         reason, ts),
    )
    _log(conn, "PICKUP_TICKET_VOIDED_BY_DISABLE", actor,
         f"取箱票 {tid} 含维修停用箱 {sorted(affected)}，整票作废；"
         f"同票未停用箱 {released} 解除锁定，旧票不再有效",
         station_code=ticket["station_code"],
         reservation_id=ticket["reservation_id"], ticket_id=tid,
         work_order_id=work_order["id"], reason=reason)
    return {"ticket_id": tid, "released_boxes": released,
            "affected_boxes": sorted(affected)}


def _rebook_competing_reservations(
    conn: sqlite3.Connection, now: datetime, actor: str,
    work_order_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    """对仍有效、无有效票的已确认预约重新分配保留名额。

    排序：首次确认时间（confirmed_at）升序，同时间按预约号升序。逐个尝试
    与已保留预约同时兑现；可行则保留，否则标记“待改约”（不占用可用量）。
    已被标记待改约的预约不参与自动保留，需调度显式恢复。
    """
    flagged = {
        r["reservation_id"]
        for r in conn.execute(
            "SELECT reservation_id FROM reservation_rebook_flags"
            " WHERE cleared_at IS NULL"
        ).fetchall()
    }
    rows = conn.execute(
        "SELECT r.* FROM customer_reservations r"
        " WHERE r.status = 'CONFIRMED'"
        " AND NOT EXISTS ("
        "   SELECT 1 FROM pickup_tickets t WHERE t.reservation_id = r.id"
        "     AND t.status IN ('ISSUED','DELIVERED','RETURNED'))"
        " ORDER BY COALESCE(r.confirmed_at, r.created_at), r.reservation_no,"
        "          r.id"
    ).fetchall()
    codes = [x["code"] for x in conn.execute(
        "SELECT code FROM stations ORDER BY code").fetchall()]
    idx = {c: i for i, c in enumerate(codes)}
    # 本次保留的预约（不含待改约标记者）构成可行性需求
    kept: list[feasibility.Demand] = []
    new_flags: list[dict[str, Any]] = []

    def allowed_of(rid: str) -> list[int]:
        sts = [
            x["station_code"] for x in conn.execute(
                "SELECT station_code FROM reservation_stations"
                " WHERE reservation_id = ? ORDER BY station_code", (rid,),
            ).fetchall()
        ]
        return [idx[s] for s in sts if s in idx]

    for r in rows:
        rid = r["id"]
        if _is_due(r["latest_pickup_at"], now):
            continue  # 过期清扫会处理，不在此标记待改约
        demand = feasibility.Demand(rid, int(r["box_count"]), allowed_of(rid))
        if rid in flagged:
            # 已是待改约：不占用供给，也不参与可行性
            continue
        trial = kept + [demand]
        supply = _available_supply(conn, codes)
        if feasibility.can_fulfill(trial, supply):
            kept = trial
            continue
        # 无法保留 -> 待改约。触发箱取该预约最早相关的停用箱（诊断用）。
        trigger = _first_disabled_box_for_reservation(conn, rid) or ""
        ts = _now()
        conn.execute(
            "INSERT OR IGNORE INTO reservation_rebook_flags"
            " (reservation_id, trigger_box, work_order_id, reason, created_at)"
            " VALUES (?,?,?,?,?)",
            (rid, trigger, work_order_id,
             "维修停用导致供给不足，需改约", ts),
        )
        new_flags.append({"reservation_id": rid,
                          "reservation_no": r["reservation_no"],
                          "trigger_box": trigger})
        for st in conn.execute(
            "SELECT station_code FROM reservation_stations"
            " WHERE reservation_id = ?", (rid,),
        ).fetchall():
            _log(conn, "RESERVATION_NEEDS_REBOOK", actor,
                 f"借箱预约 {r['reservation_no']} 因维修停用后供给不足，"
                 "标记为待改约；不再占用可用量，调度可在原期限内恢复",
                 station_code=st["station_code"],
                 reservation_id=rid, reason="维修停用")
    return new_flags


def _first_disabled_box_for_reservation(
    conn: sqlite3.Connection, reservation_id: str
) -> Optional[str]:
    row = conn.execute(
        "SELECT affected_boxes FROM pickup_ticket_voidings"
        " WHERE reservation_id = ? ORDER BY id DESC LIMIT 1",
        (reservation_id,),
    ).fetchone()
    if row is not None:
        try:
            boxes = json.loads(row["affected_boxes"])
            if boxes:
                return str(boxes[0])
        except (ValueError, TypeError):
            pass
    # 没有失票记录：取与该预约站点最近相关的一只现行停用箱做诊断标记
    row = conn.execute(
        "SELECT m.box_code FROM repair_work_order_boxes m"
        " JOIN repair_work_orders w ON w.id = m.work_order_id"
        " WHERE w.active = 1 AND m.released_at IS NULL"
        " AND EXISTS (SELECT 1 FROM reservation_stations rs"
        "   WHERE rs.reservation_id = ? AND ("
        "     rs.station_code = m.station_at_disable"
        "     OR rs.station_code IN (SELECT station_code FROM boxes b"
        "        WHERE b.code = m.box_code)))"
        " ORDER BY m.id LIMIT 1",
        (reservation_id,),
    ).fetchone()
    return row["box_code"] if row is not None else None


def _is_due(deadline: str, now: datetime) -> bool:
    try:
        return _parse_dt(deadline) <= now
    except Exception:
        return False


# ---------------- 调度：登记停用 ----------------

def disable_boxes(db, payload: dict, actor: str = "dispatch") -> dict:
    work_order_no = pick(payload, "work_order_no", "work_order_id",
                         "repair_order_no", "order_no", "work_order",
                         "repair_no", "no", "id")
    reason = pick(payload, "reason", "note", "remark", "disable_reason")
    raw_boxes = pick(payload, "box_codes", "boxes", "scans", "codes",
                     "box_list", "items", default=None)
    if raw_boxes is None:
        # 兼容每项为 {"box_code": ...} 的列表
        raw_boxes = extract_box_codes(payload)
    box_codes = normalize_str_list(raw_boxes)
    # 去重保持顺序
    seen: set[str] = set()
    ordered: list[str] = []
    for c in box_codes:
        if c not in seen:
            seen.add(c)
            ordered.append(c)

    if work_order_no is None or not str(work_order_no).strip():
        raise bad_request("必须提供维修工单号 work_order_no")
    if reason is None or not str(reason).strip():
        raise bad_request("登记维修停用必须写明原因 reason")
    if not ordered:
        raise bad_request("必须提供至少一个要停用的箱号 box_codes")
    work_order_no = str(work_order_no).strip()
    reason = str(reason).strip()

    with db.tx() as conn:
        _expire_due(conn)
        existing = conn.execute(
            "SELECT * FROM repair_work_orders WHERE work_order_no = ?",
            (work_order_no,),
        ).fetchone()
        repeated = existing is not None
        if existing is None:
            wid = _new_id("RWO")
            ts = _now()
            conn.execute(
                "INSERT INTO repair_work_orders"
                " (id, work_order_no, reason, status, active, actor,"
                "  created_at) VALUES (?,?,?, 'ACTIVE', 1, ?, ?)",
                (wid, work_order_no, reason, actor, ts),
            )
            _log(conn, "REPAIR_WORK_ORDER_CREATED", actor,
                 f"调度登记维修停用工单 {work_order_no}；原因：{reason}",
                 reason=reason, work_order_id=wid)
        else:
            wid = existing["id"]
            # 未结工单追加登记新原因/箱号；已清除工单不重新启用
            if existing["active"] == 1 and reason != existing["reason"]:
                conn.execute(
                    "UPDATE repair_work_orders SET reason = ? WHERE id = ?",
                    (reason, wid),
                )

        affected_reservations: set[str] = set()
        voided_tickets: list[dict[str, Any]] = []
        disabled_now: list[str] = []
        newly_added: list[str] = []
        tickets_to_void: dict[str, list[str]] = {}
        impacts: list[tuple[str, str, Optional[str], Optional[str], str]] = []

        for code in ordered:
            row = _box_row(conn, code)
            marker = conn.execute(
                "SELECT * FROM repair_work_order_boxes"
                " WHERE work_order_id = ? AND box_code = ?", (wid, code),
            ).fetchone()
            if marker is None:
                conn.execute(
                    "INSERT INTO repair_work_order_boxes"
                    " (work_order_id, box_code, state_at_disable,"
                    "  station_at_disable, registered_at)"
                    " VALUES (?,?,?,?,?)",
                    (wid, code, row["state"], row["station_code"], _now()),
                )
                newly_added.append(code)
            # 停用跟随箱走
            if row["state"] != "DISABLED":
                _disable_box(conn, code, reason)
                disabled_now.append(code)
                _log(conn, "BOX_REPAIR_DISABLED", actor,
                     f"箱 {code} 按维修工单 {work_order_no} 停用（登记时状态 "
                     f"{row['state']}）。停用跟随箱走，不计入可用量",
                     station_code=row["station_code"], box_code=code,
                     reason=reason, work_order_id=wid)

            # 尚未交付的取箱票：整票作废
            tb = _active_ticket_for_box(conn, code)
            if tb is not None and tb["status"] == "LOCKED":
                tickets_to_void.setdefault(tb["ticket_id"], []).append(code)
            if tb is not None:
                affected_reservations.add(tb["reservation_id"])
                impacts.append((tb["reservation_id"], code, tb["ticket_id"],
                                "包含该箱的有效票"))

            # 该箱此前因停用导致失票的预约也一并列出
            for v in conn.execute(
                "SELECT * FROM pickup_ticket_voidings ORDER BY id"
            ).fetchall():
                try:
                    vboxes = json.loads(v["affected_boxes"])
                except (ValueError, TypeError):
                    vboxes = []
                if code in vboxes:
                    affected_reservations.add(v["reservation_id"])
                    impacts.append((v["reservation_id"], code, v["ticket_id"],
                                    "取箱票因该停用箱而作废"))

        for tid, codes in tickets_to_void.items():
            ticket = conn.execute(
                "SELECT * FROM pickup_tickets WHERE id = ?", (tid,)
            ).fetchone()
            if ticket is None or ticket["status"] != "ISSUED":
                continue
            voided_tickets.append(
                _void_ticket(conn, ticket, existing or {
                    "id": wid, "work_order_no": work_order_no},
                    codes, actor, reason)
            )
            for code in codes:
                impacts.append((ticket["reservation_id"], code, tid,
                                "取箱票因停用整票作废"))

        # 受影响预约：整票作废的预约变为“已确认但无有效票”，连同其他
        # 已确认无票预约一起参与保留/待改约判定（已交付预约保持不动）。
        rebook_flags = _rebook_competing_reservations(
            conn, _now(), actor, wid)
        flagged_ids = {f["reservation_id"] for f in rebook_flags}
        for f in rebook_flags:
            affected_reservations.add(f["reservation_id"])
            impacts.append((f["reservation_id"], f.get("trigger_box") or None,
                            None, "因供给不足标记为待改约"))
        ts = _now()
        for rid, box_code, ticket_id, relation in impacts:
            conn.execute(
                "INSERT OR IGNORE INTO repair_work_order_impacts"
                " (work_order_id, reservation_id, box_code, ticket_id,"
                "  relation, created_at) VALUES (?,?,?,?,?,?)",
                (wid, rid, box_code, ticket_id, relation, ts),
            )
        work_order = conn.execute(
            "SELECT * FROM repair_work_orders WHERE id = ?", (wid,)
        ).fetchone()
        _log(conn, "REPAIR_BOXES_DISABLED", actor,
             f"维修工单 {work_order_no} 登记停用 {len(ordered)} 箱；"
             f"本次新停用 {len(disabled_now)} 箱，作废取箱票 "
             f"{len(voided_tickets)} 张，待改约预约 {len(rebook_flags)} 个",
             reason=reason, work_order_id=wid)
        out = _order_dict(conn, work_order)
        out["repeated"] = repeated
        out["disabled_now"] = disabled_now
        out["newly_registered_boxes"] = newly_added
        out["already_disabled_boxes"] = [
            c for c in ordered if c not in disabled_now
        ]
        out["voided_tickets"] = voided_tickets
        out["rebooked_reservations"] = rebook_flags
        out["message"] = (
            f"维修工单 {work_order_no} 已登记 {len(ordered)} 箱"
            + ("（重复提交，未重复停用）" if repeated and not newly_added
               else "")
            + f"；整票作废 {len(voided_tickets)} 张"
        )
        return out


# ---------------- 站点：验收 ----------------

def accept_box(db, payload: dict, actor: str,
               station_header: Optional[str] = None) -> dict:
    work_order_no = pick(payload, "work_order_no", "work_order_id",
                         "repair_order_no", "order_no", "work_order",
                         "repair_no", "no", "id")
    box_code = pick(payload, "box_code", "box", "box_no")
    body_station = pick(payload, "station_code", "station")
    if work_order_no is None or not str(work_order_no).strip():
        raise bad_request("必须提供维修工单号 work_order_no")
    if box_code is None or not str(box_code).strip():
        raise bad_request("必须提供要验收的箱号 box_code")
    work_order_no = str(work_order_no).strip()
    box_code = str(box_code).strip()
    note = pick(payload, "note", "remark", "reason")

    station = station_header or body_station
    if station_header is not None and body_station is not None \
            and body_station != station_header:
        raise forbidden("验收站点必须与 X-Station-Code 鉴权站一致")
    if not station:
        raise bad_request("必须提供验收确认在站的站点 station_code")

    with db.tx() as conn:
        _expire_due(conn)
        w = _get_work_order(conn, work_order_no)
        marker = conn.execute(
            "SELECT * FROM repair_work_order_boxes"
            " WHERE work_order_id = ? AND box_code = ?", (w["id"], box_code),
        ).fetchone()
        if marker is None:
            raise not_found(
                f"箱 {box_code} 不在维修工单 {w['work_order_no']} 的停用清单内"
            )
        if marker["released_at"] is not None:
            # 逐箱验收幂等：重复提交回放，不再二次改账（即便工单已清除）
            out = {
                "ok": True,
                "repeated": True,
                "work_order_no": w["work_order_no"],
                "box_code": box_code,
                "released_at": marker["released_at"],
                "acceptance_station": marker["acceptance_station"],
                "box": _box_out(conn, _box_row(conn, box_code)),
                "message": (
                    f"箱 {box_code} 已在工单 {w['work_order_no']} 验收合格；"
                    "重复提交未重复生效"
                ),
            }
            out["remaining_active_work_orders"] = _active_disable_markers(
                conn, [box_code]).get(box_code, [])
            return out
        if w["active"] == 0 or w["status"] == "CLEARED":
            raise conflict(
                f"维修工单 {w['work_order_no']} 已清除，不能再验收"
            )

        box = _box_row(conn, box_code)
        if box["state"] in ("LOCKED",):
            raise conflict(
                f"箱 {box_code} 当前已锁票待交付，实物尚未在站交付点确认，"
                "不能验收；待取箱票作废、实物确认在站后再验收"
            )
        if box["state"] == "LENT":
            raise conflict(
                f"箱 {box_code} 当前已借出客户，实物不在站，不能验收；"
                "客户归还、实物确认在站后再验收"
            )
        if box["state"] == "DISABLED":
            # 必须能确认实物在站：登记时在库/锁票的站点、归还实收站、
            # 或随箱单实收/跨单确认的到站站。隔离扫描不算确认在站。
            station_at = marker["station_at_disable"]
            location = box["station_code"]
            arrived_station = _arrival_station_for_disable(conn, box_code,
                                                           w["id"])
            confirmable = {s for s in (station_at, location, arrived_station)
                           if s}
            if station not in confirmable:
                raise conflict(
                    f"箱 {box_code} 当前尚无实物在 {station} 的到站/在库记录，"
                    "不能验收；隔离扫描本身不能作为确认在站的依据"
                    + (f"（登记时所在站：{station_at}）" if station_at else "")
                )
        elif box["state"] in ("IN_TRANSIT", "MISSING"):
            # 已到站但停用标记仍让 state 停留 DISABLED；理论上不会到这里
            raise conflict(
                f"箱 {box_code} 当前 {box['state']}，实物未确认在站，不能验收"
            )

        ts = _now()
        conn.execute(
            "UPDATE repair_work_order_boxes SET released_at = ?,"
            " acceptance_station = ? WHERE id = ? AND released_at IS NULL",
            (ts, station, marker["id"]),
        )
        _log(conn, "BOX_REPAIR_ACCEPTED", actor,
             f"箱 {box_code} 在 {station} 经维修工单 {w['work_order_no']} "
             "验收合格" + (f"（{note}）" if note else ""),
             station_code=station, box_code=box_code,
             work_order_id=w["id"], reason=note)

        # 工单所有箱均已验收 -> 工单清除（不替代其他工单放行）
        remaining_in_order = conn.execute(
            "SELECT COUNT(*) AS n FROM repair_work_order_boxes"
            " WHERE work_order_id = ? AND released_at IS NULL", (w["id"],),
        ).fetchone()["n"]
        if int(remaining_in_order) == 0:
            conn.execute(
                "UPDATE repair_work_orders SET status = 'CLEARED', active = 0,"
                " cleared_at = ?, cleared_reason = ? WHERE id = ?",
                (ts, note or "全部箱验收合格", w["id"]),
            )
            _log(conn, "REPAIR_WORK_ORDER_CLEARED", actor,
                 f"维修工单 {w['work_order_no']} 全部箱已验收合格，工单清除",
                 work_order_id=w["id"])

        # 该箱是否还有其他生效工单
        other = _active_disable_markers(conn, [box_code]).get(box_code, [])
        restored = False
        if not other:
            # 所有工单都已验收：在站箱恢复可用；否则保留锁定/借出/在途实状
            if box["state"] == "DISABLED":
                _transition_box(conn, box_code, "DISABLED", "AVAILABLE",
                                station)
                restored = True
                _log(conn, "BOX_REENABLED", actor,
                     f"箱 {box_code} 全部维修工单验收合格，恢复 {station} "
                     "可用库存",
                     station_code=station, box_code=box_code)
        else:
            _log(conn, "BOX_REPAIR_STILL_DISABLED", actor,
                 f"箱 {box_code} 在工单 {w['work_order_no']} 已验收，但仍涉及"
                 f"其他生效工单 {[o['work_order_no'] for o in other]}，"
                 "继续停用",
                 station_code=station, box_code=box_code)

        out = {
            "ok": True,
            "repeated": False,
            "work_order_no": w["work_order_no"],
            "box_code": box_code,
            "released_at": ts,
            "acceptance_station": station,
            "box_reenabled": restored,
            "remaining_active_work_orders": other,
            "box": _box_out(conn, _box_row(conn, box_code)),
            "message": (
                f"箱 {box_code} 已在工单 {w['work_order_no']} 验收合格"
                + ("，已恢复可用" if restored
                   else "；仍有其他工单在停用，暂不恢复")
            ),
        }
        return out


def _arrival_station_for_disable(
    conn: sqlite3.Connection, box_code: str, work_order_id: str
) -> Optional[str]:
    """维修停用期间该箱最近一次“实物到站”确认的站点（须为接收实收）。"""
    row = conn.execute(
        "SELECT ml.manifest_id, m.to_station"
        "  FROM manifest_lines ml JOIN manifests m ON m.id = ml.manifest_id"
        " WHERE ml.box_code = ? AND ml.status = 'RECEIVED'"
        " ORDER BY ml.id DESC LIMIT 1",
        (box_code,),
    ).fetchone()
    if row is not None:
        return row["to_station"]
    # 跨单确认释放到发现站的实物也属于到站确认
    q = conn.execute(
        "SELECT found_station FROM quarantine_records"
        " WHERE box_code = ? AND status = 'RELEASED'"
        " ORDER BY id DESC LIMIT 1", (box_code,),
    ).fetchone()
    if q is not None:
        return q["found_station"]
    return None


# ---------------- 查询 ----------------

def list_work_orders(db, box_code: Optional[str] = None,
                     status: Optional[str] = None,
                     station_code: Optional[str] = None) -> list[dict]:
    sql = "SELECT * FROM repair_work_orders w WHERE 1=1"
    params: list[Any] = []
    if status:
        s = status.strip().upper()
        if s in ("ACTIVE", "OPEN", "PENDING"):
            sql += " AND w.active = 1"
        elif s in ("CLEARED", "CLOSED", "DONE"):
            sql += " AND w.status = 'CLEARED'"
        else:
            sql += " AND w.status = ?"
            params.append(s)
    if box_code:
        sql += (" AND EXISTS (SELECT 1 FROM repair_work_order_boxes m"
                " WHERE m.work_order_id = w.id AND m.box_code = ?)")
        params.append(box_code)
    if station_code:
        sql += (" AND EXISTS (SELECT 1 FROM repair_work_order_boxes m"
                " WHERE m.work_order_id = w.id AND ("
                "  m.station_at_disable = ? OR m.acceptance_station = ?"
                "  OR EXISTS (SELECT 1 FROM boxes b WHERE b.code = m.box_code"
                "             AND b.station_code = ?)))")
        params += [station_code, station_code, station_code]
    sql += " ORDER BY w.created_at DESC, w.id DESC"
    with db.read() as conn:
        return [
            _order_dict(conn, w, station_code=station_code)
            for w in conn.execute(sql, params)
        ]


def get_work_order(db, key: str) -> dict:
    with db.read() as conn:
        return _order_dict(conn, _get_work_order(conn, key))


def box_trace(db, box_code: str, station_code: Optional[str] = None) -> dict:
    """单箱当前去向 + 尚待验收的工单 + 受影响的预约。"""
    with db.read() as conn:
        row = conn.execute(
            "SELECT * FROM boxes WHERE code = ?", (box_code,)
        ).fetchone()
        if row is None:
            raise not_found(f"箱 {box_code} 不存在")
        if station_code is not None:
            # 站点只能看与本站有关的箱
            related = _box_related_to_station(conn, row, station_code)
            if not related:
                raise forbidden("该箱与本站无关，无权查看")
        markers = _active_disable_markers(conn, [box_code]).get(box_code, [])
        all_markers = [
            dict(r) for r in conn.execute(
                "SELECT m.*, w.work_order_no, w.reason, w.status, w.active"
                " FROM repair_work_order_boxes m"
                " JOIN repair_work_orders w ON w.id = m.work_order_id"
                " WHERE m.box_code = ? ORDER BY m.id", (box_code,),
            ).fetchall()
        ]
        affected = _affected_reservations_for_box(conn, box_code)
        if station_code is not None:
            affected = _filter_reservations_for_station(conn, affected,
                                                        station_code)
        location = _display_location(conn, box_code, row["state"],
                                     row["station_code"])
        out = {
            "box_code": box_code,
            "state": row["state"],
            "station_code": row["station_code"],
            "disabled": bool(markers),
            "repair_work_orders": markers,
            "pending_acceptance_work_orders": markers,
            "all_work_orders": all_markers,
            "location": location,
            "affected_reservations": affected,
            "can_accept_at": _acceptable_stations(conn, box_code, markers, row),
        }
        return out


def _acceptable_stations(conn: sqlite3.Connection, box_code: str,
                         markers: list[dict], box: sqlite3.Row) -> list[str]:
    if box["state"] != "DISABLED" or not markers:
        return []
    stations: set[str] = set()
    for m in markers:
        marker = conn.execute(
            "SELECT * FROM repair_work_order_boxes WHERE work_order_id = ?"
            " AND box_code = ?", (m["work_order_id"], box_code),
        ).fetchone()
        if marker is None:
            continue
        if marker["station_at_disable"]:
            stations.add(marker["station_at_disable"])
        arr = _arrival_station_for_disable(conn, box_code,
                                           m["work_order_id"])
        if arr:
            stations.add(arr)
    # 锁票/借出的箱实物不在站，不能验收
    if box["state"] in ("LOCKED", "LENT"):
        return []
    # 若当前停留在某站（到站后未迁移），也允许该站验收
    if box["station_code"]:
        stations.add(box["station_code"])
    return sorted(stations)


def _box_related_to_station(conn: sqlite3.Connection, box: sqlite3.Row,
                            station_code: str) -> bool:
    code = box["code"]
    if box["station_code"] == station_code:
        return True
    if conn.execute(
        "SELECT 1 FROM ticket_boxes tb JOIN pickup_tickets t"
        " ON t.id = tb.ticket_id WHERE tb.box_code = ?"
        " AND (t.station_code = ? OR tb.station_code = ?)"
        " AND tb.status IN ('LOCKED','DELIVERED')",
        (code, station_code, station_code),
    ).fetchone():
        return True
    if conn.execute(
        "SELECT 1 FROM manifest_lines ml JOIN manifests m ON m.id = ml.manifest_id"
        " WHERE ml.box_code = ? AND (m.from_station = ? OR m.to_station = ?)",
        (code, station_code, station_code),
    ).fetchone():
        return True
    if conn.execute(
        "SELECT 1 FROM repair_work_order_boxes m"
        " WHERE m.box_code = ? AND (m.station_at_disable = ?"
        " OR m.acceptance_station = ?)",
        (code, station_code, station_code),
    ).fetchone():
        return True
    return False


def _affected_reservations_for_box(conn: sqlite3.Connection,
                                   box_code: str) -> list[dict]:
    """该箱当前涉及的客户预约（有效票、失票、待改约）。"""
    out: list[dict] = []
    seen: set[str] = set()
    # 1) 工单影响记录（失票/待改约/含该箱的有效票）
    for imp in conn.execute(
        "SELECT * FROM repair_work_order_impacts WHERE box_code = ?"
        " ORDER BY id", (box_code,),
    ).fetchall():
        rid = imp["reservation_id"]
        if rid in seen:
            continue
        seen.add(rid)
        out.append(_reservation_brief(conn, rid, reason=imp["relation"],
                                      ticket_id=imp["ticket_id"]))
    # 2) 当前票内含该箱（锁定/已交付）
    for tb in conn.execute(
        "SELECT tb.*, t.status AS ticket_status FROM ticket_boxes tb"
        " JOIN pickup_tickets t ON t.id = tb.ticket_id"
        " WHERE tb.box_code = ? AND tb.status IN ('LOCKED','DELIVERED')",
        (box_code,),
    ).fetchall():
        rid = tb["reservation_id"]
        if rid in seen:
            continue
        seen.add(rid)
        out.append(_reservation_brief(conn, rid, reason="包含该箱的取箱票",
                                      ticket_id=tb["ticket_id"]))
    return out


def _affected_reservations_for_order(conn: sqlite3.Connection,
                                     work_order_id: str) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for imp in conn.execute(
        "SELECT * FROM repair_work_order_impacts WHERE work_order_id = ?"
        " ORDER BY id", (work_order_id,),
    ).fetchall():
        rid = imp["reservation_id"]
        if rid in seen:
            continue
        seen.add(rid)
        out.append(_reservation_brief(conn, rid, reason=imp["relation"],
                                      ticket_id=imp["ticket_id"]))
    return out


def _reservation_brief(conn: sqlite3.Connection, rid: str,
                       reason: Optional[str] = None,
                       ticket_id: Optional[str] = None) -> dict:
    r = conn.execute(
        "SELECT * FROM customer_reservations WHERE id = ?", (rid,)
    ).fetchone()
    flagged = conn.execute(
        "SELECT 1 FROM reservation_rebook_flags WHERE reservation_id = ?"
        " AND cleared_at IS NULL", (rid,),
    ).fetchone() is not None
    d = {
        "reservation_id": rid,
        "reservation_no": r["reservation_no"] if r else None,
        "customer_code": r["customer_code"] if r else None,
        "box_count": r["box_count"] if r else None,
        "status": r["status"] if r else None,
        "latest_pickup_at": r["latest_pickup_at"] if r else None,
        "confirmed_at": r["confirmed_at"] if r else None,
        "needs_rebook": flagged,
        "ticket_id": ticket_id,
        "relation": reason,
    }
    return d


def _filter_reservations_for_station(
    conn: sqlite3.Connection, reservations: list[dict], station_code: str
) -> list[dict]:
    """站点只看到与本站在预约范围内相关的预约，不暴露别站客户预约。"""
    out = []
    for r in reservations:
        rid = r["reservation_id"]
        related = conn.execute(
            "SELECT 1 FROM reservation_stations WHERE reservation_id = ?"
            " AND station_code = ?", (rid, station_code),
        ).fetchone()
        t = conn.execute(
            "SELECT 1 FROM pickup_tickets WHERE reservation_id = ?"
            " AND station_code = ?", (rid, station_code),
        ).fetchone()
        if related is None and t is None:
            continue
        out.append(r)
    return out


# ---------------- 调度：恢复待改约预约 ----------------

def rebook_reservation(db, key: str, actor: str = "dispatch",
                       reason: Optional[str] = None) -> dict:
    with db.tx() as conn:
        now = datetime.now(timezone.utc)
        _expire_due(conn, now)
        r = _get_reservation_any(conn, key)
        rid = r["id"]
        flag = conn.execute(
            "SELECT * FROM reservation_rebook_flags WHERE reservation_id = ?"
            " AND cleared_at IS NULL", (rid,),
        ).fetchone()
        if flag is None:
            raise conflict(
                f"预约 {r['reservation_no']} 当前不是待改约状态，无需恢复"
            )
        if r["status"] == "EXPIRED" or _is_due(r["latest_pickup_at"], now):
            raise conflict(
                f"预约 {r['reservation_no']} 已超过原最晚取箱时间，不能恢复"
            )
        if r["status"] != "CONFIRMED":
            raise conflict(
                f"预约 {r['reservation_no']} 当前状态 {r['status']}，不能恢复"
            )

        codes = [x["code"] for x in conn.execute(
            "SELECT code FROM stations ORDER BY code").fetchall()]
        idx = {c: i for i, c in enumerate(codes)}
        stations = [
            x["station_code"] for x in conn.execute(
                "SELECT station_code FROM reservation_stations"
                " WHERE reservation_id = ? ORDER BY station_code", (rid,),
            ).fetchall()
        ]
        demand = feasibility.Demand(
            rid, int(r["box_count"]), [idx[s] for s in stations if s in idx]
        )
        # 与所有其他保留中的有效预约同时可兑现才允许恢复
        others = _kept_demands_excluding(conn, rid, idx, now)
        supply = _available_supply(conn, codes)
        if not feasibility.can_fulfill(others + [demand], supply):
            raise conflict(
                f"预约 {r['reservation_no']} 无法在原期限内恢复：当前可用量"
                "不足以在不挤掉其他确认预约的前提下兑现。恢复需等待供给或"
                "取消其他预约后再试"
            )
        ts = _now()
        conn.execute(
            "UPDATE reservation_rebook_flags SET cleared_at = ?,"
            " cleared_reason = ? WHERE id = ?", (ts, reason, flag["id"]),
        )
        for st in stations:
            _log(conn, "RESERVATION_REBOOK_RESTORED", actor,
                 f"调度将待改约预约 {r['reservation_no']} 恢复为可兑现；"
                 "不自动签票、不复活旧票"
                 + (f"；原因：{reason}" if reason else ""),
                 station_code=st, reservation_id=rid, reason=reason)
        out = _reservation_brief(conn, rid, reason="调度恢复")
        out["cleared_at"] = ts
        out["message"] = (
            f"预约 {r['reservation_no']} 已恢复；需重新签票，旧票不复活"
        )
        return out


def _kept_demands_excluding(conn: sqlite3.Connection, exclude_rid: str,
                            idx: dict[str, int], now: datetime
                            ) -> list[feasibility.Demand]:
    flagged = {
        x["reservation_id"] for x in conn.execute(
            "SELECT reservation_id FROM reservation_rebook_flags"
            " WHERE cleared_at IS NULL").fetchall()
    }
    rows = conn.execute(
        "SELECT r.* FROM customer_reservations r WHERE r.status = 'CONFIRMED'"
        " AND NOT EXISTS (SELECT 1 FROM pickup_tickets t"
        "   WHERE t.reservation_id = r.id"
        "     AND t.status IN ('ISSUED','DELIVERED','RETURNED'))"
    ).fetchall()
    out: list[feasibility.Demand] = []
    for r in rows:
        rid = r["id"]
        if rid == exclude_rid or rid in flagged:
            continue
        if _is_due(r["latest_pickup_at"], now):
            continue
        sts = [x["station_code"] for x in conn.execute(
            "SELECT station_code FROM reservation_stations"
            " WHERE reservation_id = ?", (rid,)).fetchall()]
        out.append(feasibility.Demand(
            rid, int(r["box_count"]), [idx[s] for s in sts if s in idx]))
    return out


# ---------------- 预约字段扩展（待改约标记） ----------------

def rebook_flag_for(conn: sqlite3.Connection,
                    reservation_id: str) -> Optional[dict]:
    row = conn.execute(
        "SELECT * FROM reservation_rebook_flags WHERE reservation_id = ?"
        " AND cleared_at IS NULL", (reservation_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def active_rebook_reservation_ids(conn: sqlite3.Connection) -> set[str]:
    return {
        r["reservation_id"] for r in conn.execute(
            "SELECT reservation_id FROM reservation_rebook_flags"
            " WHERE cleared_at IS NULL").fetchall()
    }
