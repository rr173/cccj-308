"""SQLite 连接管理、schema 与事务封装。

所有写操作走同一把进程锁 + BEGIN IMMEDIATE，保证 FastAPI 多线程下
同一时刻只有一个写事务；状态迁移全部用带 WHERE 条件的 UPDATE 并检查
rowcount，作为竞争条件下的最后一道防线。
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS stations (
    code       TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS boxes (
    code         TEXT PRIMARY KEY,
    -- AVAILABLE 在站可用 / IN_TRANSIT 在途 / MISSING 缺箱待查 /
    -- RETURNING 调度确认退回中（保留）/
    -- LOCKED 已签取箱票锁定在签票站、待交付 /
    -- LENT 已交付借箱客户、尚未归还
    state        TEXT NOT NULL CHECK (state IN
                 ('AVAILABLE', 'IN_TRANSIT', 'MISSING', 'RETURNING',
                  'LOCKED', 'LENT')),
    -- AVAILABLE / LOCKED 时指向持有/锁定站；在途/待查/借出时为 NULL
    station_code TEXT REFERENCES stations(code),
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS manifests (
    id           TEXT PRIMARY KEY,
    from_station TEXT NOT NULL REFERENCES stations(code),
    to_station   TEXT NOT NULL REFERENCES stations(code),
    -- IN_TRANSIT 已发运 / OPENED 已首次开封（可能仍有未结差异）/ CLOSED 全部结清
    status       TEXT NOT NULL CHECK (status IN
                 ('IN_TRANSIT', 'OPENED', 'CLOSED')),
    created_at   TEXT NOT NULL,
    opened_at    TEXT,
    CHECK (from_station <> to_station)
);

CREATE TABLE IF NOT EXISTS manifest_lines (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    manifest_id TEXT NOT NULL REFERENCES manifests(id),
    box_code    TEXT NOT NULL,
    seal_no     TEXT NOT NULL,
    -- IN_TRANSIT 在途 / RECEIVED 实收 / MISSING 缺箱待查
    -- RESOLVED_MISSING 调度确认退回发送站 / CROSS_RESOLVED 跨单确认在他站找到
    status      TEXT NOT NULL CHECK (status IN
                ('IN_TRANSIT', 'RECEIVED', 'MISSING',
                 'RESOLVED_MISSING', 'CROSS_RESOLVED')),
    resolved_at TEXT,
    UNIQUE (manifest_id, box_code)
);

-- 同一箱单只能首次开封一次（DB 层硬约束）
CREATE TABLE IF NOT EXISTS openings (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    manifest_id      TEXT NOT NULL UNIQUE REFERENCES manifests(id),
    station_code     TEXT NOT NULL REFERENCES stations(code),
    idempotency_key  TEXT,
    note             TEXT,
    created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS opening_scans (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    opening_id INTEGER NOT NULL REFERENCES openings(id),
    box_code   TEXT NOT NULL,
    seal_no    TEXT,
    UNIQUE (opening_id, box_code)
);

-- 箱单外实物隔离记录。box_code 故意不加外键：扫到的可能是系统里
-- 根本不存在的箱号；已知箱也保留其账面状态，不在此表改写。
CREATE TABLE IF NOT EXISTS quarantine_records (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    box_code       TEXT NOT NULL,
    found_station  TEXT NOT NULL REFERENCES stations(code),
    manifest_id    TEXT NOT NULL REFERENCES manifests(id),
    status         TEXT NOT NULL CHECK (status IN
                   ('QUARANTINED', 'RELEASED')),
    note           TEXT,
    created_at     TEXT NOT NULL,
    released_at    TEXT,
    release_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_quarantine_box ON quarantine_records(box_code);
CREATE INDEX IF NOT EXISTS idx_quarantine_station
    ON quarantine_records(found_station, status);

-- 交接、差异、补扫与调度更正的统一审计流水
CREATE TABLE IF NOT EXISTS correction_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type   TEXT NOT NULL,
    box_code     TEXT,
    manifest_id  TEXT,
    station_code TEXT,
    actor        TEXT NOT NULL,
    reason       TEXT,
    detail       TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    reservation_id TEXT,
    ticket_id      TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_station ON correction_events(station_code);
CREATE INDEX IF NOT EXISTS idx_events_manifest ON correction_events(manifest_id);
CREATE INDEX IF NOT EXISTS idx_events_reservation
    ON correction_events(reservation_id);
CREATE INDEX IF NOT EXISTS idx_events_ticket ON correction_events(ticket_id);

-- 幂等请求回放（与业务写在同一事务内落库）
CREATE TABLE IF NOT EXISTS idempotent_requests (
    key           TEXT PRIMARY KEY,
    response_json TEXT NOT NULL,
    created_at     TEXT NOT NULL
);

-- 客户借箱预约。预约号由调度录入，业务唯一。
-- CONFIRMED 已确认（含未签票与已签票未交付）/ DELIVERED 已交付 /
-- CANCELLED 调度取消 / EXPIRED 过最晚取箱时间未交付失效
CREATE TABLE IF NOT EXISTS customer_reservations (
    id               TEXT PRIMARY KEY,
    reservation_no   TEXT NOT NULL UNIQUE,
    customer_code    TEXT NOT NULL,
    box_count        INTEGER NOT NULL CHECK (box_count > 0),
    latest_pickup_at TEXT NOT NULL,
    status           TEXT NOT NULL CHECK (status IN
                     ('CONFIRMED', 'DELIVERED', 'CANCELLED', 'EXPIRED')),
    cancel_reason    TEXT,
    created_at       TEXT NOT NULL,
    confirmed_at     TEXT,
    delivered_at     TEXT,
    cancelled_at     TEXT,
    expired_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_reservations_status
    ON customer_reservations(status, latest_pickup_at);
CREATE INDEX IF NOT EXISTS idx_reservations_customer
    ON customer_reservations(customer_code);

-- 预约允许取箱的站点（每预约至少一个）
CREATE TABLE IF NOT EXISTS reservation_stations (
    reservation_id TEXT NOT NULL
                   REFERENCES customer_reservations(id) ON DELETE CASCADE,
    station_code   TEXT NOT NULL REFERENCES stations(code),
    PRIMARY KEY (reservation_id, station_code)
);

-- 取箱票：一个预约至多一张（reservation_id 唯一）
-- ISSUED 已签发待交付 / DELIVERED 已交付（仍可分批收回）/
-- CANCELLED 随预约取消 / EXPIRED 随预约过期失效
CREATE TABLE IF NOT EXISTS pickup_tickets (
    id              TEXT PRIMARY KEY,
    reservation_id  TEXT NOT NULL UNIQUE
                    REFERENCES customer_reservations(id),
    station_code    TEXT NOT NULL REFERENCES stations(code),
    status          TEXT NOT NULL CHECK (status IN
                    ('ISSUED', 'DELIVERED', 'RETURNED',
                     'CANCELLED', 'EXPIRED')),
    idempotency_key TEXT,
    note            TEXT,
    created_at      TEXT NOT NULL,
    delivered_at    TEXT,
    closed_at       TEXT,
    cancelled_at    TEXT,
    expired_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_tickets_station
    ON pickup_tickets(station_code, status);

-- 票内整组箱及其借还轨迹。
-- LOCKED 签票锁定 / DELIVERED 已交付尚在外 / RETURNED 已收回 /
-- RELEASED 因取消或过期解除锁定（未交付）
CREATE TABLE IF NOT EXISTS ticket_boxes (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id           TEXT NOT NULL REFERENCES pickup_tickets(id),
    reservation_id      TEXT NOT NULL REFERENCES customer_reservations(id),
    box_code            TEXT NOT NULL,
    station_code        TEXT NOT NULL REFERENCES stations(code),
    status              TEXT NOT NULL CHECK (status IN
                        ('LOCKED', 'DELIVERED', 'RETURNED', 'RELEASED')),
    created_at          TEXT NOT NULL,
    delivered_at        TEXT,
    returned_at         TEXT,
    return_station_code TEXT REFERENCES stations(code),
    return_note         TEXT,
    UNIQUE (ticket_id, box_code)
);
CREATE INDEX IF NOT EXISTS idx_ticket_boxes_box
    ON ticket_boxes(box_code);
CREATE INDEX IF NOT EXISTS idx_ticket_boxes_status
    ON ticket_boxes(status);

-- 硬约束：同一个箱同一时刻至多参与一张有效票（锁定或已交付未还）。
-- 箱状态条件 UPDATE 之外的 DB 层兜底，重启后依然成立。
CREATE UNIQUE INDEX IF NOT EXISTS uq_ticket_box_active
    ON ticket_boxes(box_code)
    WHERE status IN ('LOCKED', 'DELIVERED');

-- ==================================================================
-- 月结计费（只读借还记录，绝不回写库存/原票）
-- ==================================================================

-- 调度计费更正：晚录入还箱后，对“已收回票内单箱”确认实际归还时间。
-- 只影响计费口径，不修改 ticket_boxes / pickup_tickets / boxes。
-- 新更正会把同一票同一箱的旧更正置为已取代（superseded_by_id），
-- 保留完整审计轨迹。correction_no 业务唯一，重试不重复生效。
CREATE TABLE IF NOT EXISTS billing_corrections (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    correction_no      TEXT NOT NULL UNIQUE,
    customer_code      TEXT NOT NULL,
    ticket_id          TEXT NOT NULL REFERENCES pickup_tickets(id),
    reservation_id     TEXT NOT NULL REFERENCES customer_reservations(id),
    box_code           TEXT NOT NULL,
    delivered_at       TEXT NOT NULL,
    system_returned_at TEXT NOT NULL,
    actual_returned_at TEXT NOT NULL,
    reason             TEXT NOT NULL,
    actor              TEXT,
    superseded_by_id   INTEGER,
    created_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_billing_corrections_customer
    ON billing_corrections(customer_code, created_at);
CREATE INDEX IF NOT EXISTS idx_billing_corrections_active
    ON billing_corrections(ticket_id, box_code, superseded_by_id);

-- 已出账单：每客户每服务月至多一张，重复关账直接返回原账单。
CREATE TABLE IF NOT EXISTS billing_bills (
    id                    TEXT PRIMARY KEY,
    customer_code         TEXT NOT NULL,
    service_month         TEXT NOT NULL,           -- YYYY-MM（UTC 自然月）
    period_start          TEXT NOT NULL,
    period_end            TEXT NOT NULL,
    status                TEXT NOT NULL CHECK (status IN ('ISSUED', 'CLOSED')),
    total_box_days        INTEGER NOT NULL,
    free_box_days         INTEGER NOT NULL,
    billable_box_days     INTEGER NOT NULL,
    gross_amount_cents    INTEGER NOT NULL,
    discount_amount_cents INTEGER NOT NULL,
    original_amount_cents INTEGER NOT NULL,
    adjustment_cents      INTEGER NOT NULL,
    total_amount_cents    INTEGER NOT NULL,
    created_at            TEXT NOT NULL,
    UNIQUE (customer_code, service_month)
);
CREATE INDEX IF NOT EXISTS idx_billing_bills_customer
    ON billing_bills(customer_code, service_month);

-- 账单原始费用明细：按原取箱票的每只箱，含免费箱日如何分配。
CREATE TABLE IF NOT EXISTS billing_bill_lines (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    bill_id               TEXT NOT NULL REFERENCES billing_bills(id),
    ticket_id             TEXT NOT NULL,
    reservation_id        TEXT NOT NULL,
    reservation_no        TEXT,
    box_code              TEXT NOT NULL,
    delivered_at          TEXT,
    billing_returned_at   TEXT,
    system_returned_at    TEXT,
    return_source         TEXT,
    correction_no         TEXT,
    box_days              INTEGER NOT NULL,
    free_days             INTEGER NOT NULL,
    billable_days         INTEGER NOT NULL,
    gross_amount_cents    INTEGER NOT NULL,
    discount_cents        INTEGER NOT NULL,
    amount_cents          INTEGER NOT NULL,
    occupied_dates        TEXT NOT NULL,
    free_dates            TEXT NOT NULL,
    paid_dates            TEXT NOT NULL,
    detail_json           TEXT
);
CREATE INDEX IF NOT EXISTS idx_billing_bill_lines_bill
    ON billing_bill_lines(bill_id);
CREATE INDEX IF NOT EXISTS idx_billing_bill_lines_key
    ON billing_bill_lines(bill_id, ticket_id, box_code);

-- 已关账月份发生计费更正后的历史差额。差额先挂在客户最早尚未关账
-- 的月份（target_month），随该月关账一次性入账；同一原服务月多次更正
-- 时按“当前已入账金额”计算增量净差，允许为负。
CREATE TABLE IF NOT EXISTS billing_adjustments (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_code          TEXT NOT NULL,
    target_month           TEXT NOT NULL,          -- 最早未关账月
    original_month         TEXT NOT NULL,          -- 原服务月
    original_bill_id       TEXT NOT NULL REFERENCES billing_bills(id),
    ticket_id              TEXT NOT NULL,
    reservation_id         TEXT,
    reservation_no         TEXT,
    box_code               TEXT NOT NULL,
    previous_amount_cents  INTEGER NOT NULL DEFAULT 0,
    new_amount_cents       INTEGER NOT NULL DEFAULT 0,
    delta_cents            INTEGER NOT NULL,
    correction_id          INTEGER REFERENCES billing_corrections(id),
    correction_no          TEXT,
    reason                 TEXT,
    status                 TEXT NOT NULL CHECK (status IN ('PENDING', 'ISSUED')),
    bill_id                TEXT REFERENCES billing_bills(id),
    created_at             TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_billing_adjustments_target
    ON billing_adjustments(customer_code, target_month, status);
CREATE INDEX IF NOT EXISTS idx_billing_adjustments_original
    ON billing_adjustments(customer_code, original_month);
"""

# 旧库 boxes 的 CHECK 不含新借箱状态；SQLite 不能直接改 CHECK，
# 按官方推荐流程重建表并原样保留数据。
_BOXES_MIGRATION = """
BEGIN IMMEDIATE;
CREATE TABLE _boxes_new (
    code         TEXT PRIMARY KEY,
    state        TEXT NOT NULL CHECK (state IN
                 ('AVAILABLE', 'IN_TRANSIT', 'MISSING', 'RETURNING',
                  'LOCKED', 'LENT')),
    station_code TEXT REFERENCES stations(code),
    created_at   TEXT NOT NULL
);
INSERT INTO _boxes_new (code, state, station_code, created_at)
    SELECT code, state, station_code, created_at FROM boxes;
DROP TABLE boxes;
ALTER TABLE _boxes_new RENAME TO boxes;
COMMIT;
"""


class Database:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False：配合自管锁跨线程共用一个连接
        self._conn = sqlite3.connect(
            path, check_same_thread=False, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            row = self._conn.execute(
                "SELECT sql FROM sqlite_master"
                " WHERE type='table' AND name='boxes'"
            ).fetchone()
            # 旧版本 boxes 表的 CHECK 缺少借箱新状态，先无损重建
            if row is not None and row[0] and "LOCKED" not in row[0]:
                self._conn.executescript(_BOXES_MIGRATION)

            # 旧库 correction_events 没有借箱关联列；必须在执行 SCHEMA
            # （其中有引用这两列的索引）之前先补列，否则建索引会失败。
            ce = self._conn.execute(
                "SELECT 1 FROM sqlite_master"
                " WHERE type='table' AND name='correction_events'"
            ).fetchone()
            if ce is not None:
                cols = {
                    r[1]
                    for r in self._conn.execute(
                        "PRAGMA table_info(correction_events)"
                    ).fetchall()
                }
                if "reservation_id" not in cols:
                    self._conn.execute(
                        "ALTER TABLE correction_events"
                        " ADD COLUMN reservation_id TEXT"
                    )
                if "ticket_id" not in cols:
                    self._conn.execute(
                        "ALTER TABLE correction_events ADD COLUMN ticket_id TEXT"
                    )

            self._conn.executescript(SCHEMA)

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """串行化的写事务：BEGIN IMMEDIATE 立即拿写锁。"""
        with self._lock:
            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._conn

    def close(self) -> None:
        with self._lock:
            self._conn.close()
