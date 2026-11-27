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
    -- LENT 已交付借箱客户、尚未归还 /
    -- DISABLED 维修停用（停用跟随箱走；实物去向由工单/票/箱单另行记录）
    state        TEXT NOT NULL CHECK (state IN
                 ('AVAILABLE', 'IN_TRANSIT', 'MISSING', 'RETURNING',
                  'LOCKED', 'LENT', 'DISABLED')),
    -- AVAILABLE / LOCKED / DISABLED 时记录所在/原站；在途/待查/借出时为 NULL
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
    ticket_id      TEXT,
    work_order_id  TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_station ON correction_events(station_code);
CREATE INDEX IF NOT EXISTS idx_events_manifest ON correction_events(manifest_id);
CREATE INDEX IF NOT EXISTS idx_events_reservation
    ON correction_events(reservation_id);
CREATE INDEX IF NOT EXISTS idx_events_ticket ON correction_events(ticket_id);
CREATE INDEX IF NOT EXISTS idx_events_work_order
    ON correction_events(work_order_id);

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

-- 取箱票：一个预约当前至多一张有效票。因维修停用整票作废后，原票记录
-- 必须保留，同时允许同一预约重新签发**新票号**——故 reservation_id 不再
-- 加 UNIQUE 约束，改用“有效票”部分唯一索引兜底。
-- ISSUED 已签发待交付 / DELIVERED 已交付（仍可分批收回）/
-- CANCELLED 随预约取消或因停用整票作废 / EXPIRED 随预约过期失效
CREATE TABLE IF NOT EXISTS pickup_tickets (
    id              TEXT PRIMARY KEY,
    reservation_id  TEXT NOT NULL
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
CREATE INDEX IF NOT EXISTS idx_tickets_reservation
    ON pickup_tickets(reservation_id, status);
-- 同一预约同一时刻至多一张有效票（作废/过期的旧票保留但不再占位）
CREATE UNIQUE INDEX IF NOT EXISTS uq_ticket_active_reservation
    ON pickup_tickets(reservation_id)
    WHERE status IN ('ISSUED', 'DELIVERED', 'RETURNED');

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
-- 周转箱维修停用工单（停用跟随箱走，验收合格才解除）
-- ==================================================================

-- 调度按工单号登记的维修停用工单。active=1 表示该工单当前仍要求
-- 工单内尚未验收的箱保持停用；同一工单号重试不重复生效。
CREATE TABLE IF NOT EXISTS repair_work_orders (
    id              TEXT PRIMARY KEY,
    work_order_no   TEXT NOT NULL UNIQUE,
    reason          TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('ACTIVE', 'CLEARED')),
    active          INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    actor           TEXT,
    created_at      TEXT NOT NULL,
    cleared_at      TEXT,
    cleared_reason  TEXT
);
CREATE INDEX IF NOT EXISTS idx_repair_orders_active
    ON repair_work_orders(active, work_order_no);

-- 工单登记停用的箱。每只箱对每张工单至多一条；released_at 非空表示
-- 该箱已就该工单验收合格。acceptance_station 记录验收确认在站的站点
-- （登记时在库/锁票则为其所在站；在途/待查/借出则为空，须实物到站后
-- 才能验收）。
CREATE TABLE IF NOT EXISTS repair_work_order_boxes (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_id      TEXT NOT NULL REFERENCES repair_work_orders(id),
    box_code           TEXT NOT NULL,
    state_at_disable   TEXT NOT NULL,
    station_at_disable TEXT,
    registered_at      TEXT NOT NULL,
    released_at        TEXT,
    acceptance_station TEXT REFERENCES stations(code),
    UNIQUE (work_order_id, box_code)
);
CREATE INDEX IF NOT EXISTS idx_repair_order_boxes_box
    ON repair_work_order_boxes(box_code, released_at);
CREATE INDEX IF NOT EXISTS idx_repair_order_boxes_order
    ON repair_work_order_boxes(work_order_id, released_at);

-- 因维修停用而整票作废的取箱票：保留原票记录，解除同票其他箱的锁定，
-- 但不重新启用该票。affected_boxes 为触发作废的停用箱（JSON 数组）。
CREATE TABLE IF NOT EXISTS pickup_ticket_voidings (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id      TEXT NOT NULL UNIQUE REFERENCES pickup_tickets(id),
    reservation_id TEXT NOT NULL REFERENCES customer_reservations(id),
    work_order_id  TEXT NOT NULL REFERENCES repair_work_orders(id),
    affected_boxes TEXT NOT NULL,
    reason         TEXT,
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ticket_voidings_reservation
    ON pickup_ticket_voidings(reservation_id);

-- 因停用而失去有效票、被标记为“待改约”的预约；调度可在原取箱期限内
-- 恢复，恢复后不自动签票、不复活旧票。
CREATE TABLE IF NOT EXISTS reservation_rebook_flags (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    reservation_id TEXT NOT NULL
                   REFERENCES customer_reservations(id),
    trigger_box    TEXT NOT NULL,
    work_order_id  TEXT,
    reason         TEXT,
    created_at     TEXT NOT NULL,
    cleared_at     TEXT,
    cleared_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_rebook_flags_active
    ON reservation_rebook_flags(cleared_at);
-- 同一预约同一时刻至多一个生效的“待改约”标记；历史标记保留审计。
-- 允许恢复后再次因新的停用故障被重新标记。
CREATE UNIQUE INDEX IF NOT EXISTS uq_rebook_flag_active
    ON reservation_rebook_flags(reservation_id)
    WHERE cleared_at IS NULL;

-- 维修停用工单“本次受影响的预约”关联（含失票、票内包含停用箱、被标
-- 待改约等关系），供按箱/按工单查询。
CREATE TABLE IF NOT EXISTS repair_work_order_impacts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_id  TEXT NOT NULL REFERENCES repair_work_orders(id),
    reservation_id TEXT NOT NULL REFERENCES customer_reservations(id),
    box_code       TEXT,
    ticket_id      TEXT,
    relation       TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    UNIQUE (work_order_id, reservation_id, box_code, relation)
);
CREATE INDEX IF NOT EXISTS idx_repair_impacts_order
    ON repair_work_order_impacts(work_order_id);
CREATE INDEX IF NOT EXISTS idx_repair_impacts_reservation
    ON repair_work_order_impacts(reservation_id);
CREATE INDEX IF NOT EXISTS idx_repair_impacts_box
    ON repair_work_order_impacts(box_code);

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
                  'LOCKED', 'LENT', 'DISABLED')),
    station_code TEXT REFERENCES stations(code),
    created_at   TEXT NOT NULL
);
INSERT INTO _boxes_new (code, state, station_code, created_at)
    SELECT code, state, station_code, created_at FROM boxes;
DROP TABLE boxes;
ALTER TABLE _boxes_new RENAME TO boxes;
COMMIT;
"""


# 旧库 pickup_tickets.reservation_id 带 UNIQUE，导致失票后无法用新票号
# 重新签票。SQLite 不能删列级 UNIQUE，按官方推荐流程重建表；原票记录与
# 全部数据原样保留，改由“有效票”部分唯一索引兜底。
_TICKETS_RESIGN_MIGRATION = """
BEGIN IMMEDIATE;
CREATE TABLE _tickets_new (
    id              TEXT PRIMARY KEY,
    reservation_id  TEXT NOT NULL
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
INSERT INTO _tickets_new
    (id, reservation_id, station_code, status, idempotency_key, note,
     created_at, delivered_at, closed_at, cancelled_at, expired_at)
    SELECT id, reservation_id, station_code, status, idempotency_key, note,
           created_at, delivered_at, closed_at, cancelled_at, expired_at
      FROM pickup_tickets;
DROP TABLE pickup_tickets;
ALTER TABLE _tickets_new RENAME TO pickup_tickets;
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
            resign = False
            pt = self._conn.execute(
                "SELECT sql FROM sqlite_master"
                " WHERE type='table' AND name='pickup_tickets'"
            ).fetchone()
            if pt is not None and pt[0]:
                norm = " ".join(pt[0].split())
                resign = (
                    "reservation_id TEXT NOT NULL UNIQUE" in norm
                    or "reservation_id TEXT UNIQUE" in norm
                    or "UNIQUE (reservation_id)" in norm
                )
            rebuild_boxes = bool(
                row is not None and row[0] and (
                    "LOCKED" not in row[0] or "DISABLED" not in row[0]
                )
            )
            # 表重建期间必须关闭外键强制（billing_corrections 等表引用
            # pickup_tickets；SQLite 在事务内不能切换该 PRAGMA）。
            if rebuild_boxes or resign:
                self._conn.execute("PRAGMA foreign_keys=OFF")
            try:
                # 旧版本 boxes 表的 CHECK 缺少借箱/停用新状态，先无损重建
                if rebuild_boxes:
                    self._conn.executescript(_BOXES_MIGRATION)

                # 旧库 pickup_tickets.reservation_id 的列级 UNIQUE 无法让
                # 失票后的预约用新票号重签；重建表并移除该约束。
                if resign:
                    self._conn.executescript(_TICKETS_RESIGN_MIGRATION)
            finally:
                if rebuild_boxes or resign:
                    self._conn.execute("PRAGMA foreign_keys=ON")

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
                if "work_order_id" not in cols:
                    self._conn.execute(
                        "ALTER TABLE correction_events"
                        " ADD COLUMN work_order_id TEXT"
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
