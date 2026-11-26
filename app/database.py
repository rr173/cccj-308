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
    -- AVAILABLE 可用 / IN_TRANSIT 在途 / MISSING 缺箱待查 / RETURNING 调度确认退回中
    state        TEXT NOT NULL CHECK (state IN
                 ('AVAILABLE', 'IN_TRANSIT', 'MISSING', 'RETURNING')),
    -- 仅 AVAILABLE 时指向持有站；在途/待查时为 NULL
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
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_station ON correction_events(station_code);
CREATE INDEX IF NOT EXISTS idx_events_manifest ON correction_events(manifest_id);

-- 幂等请求回放（与业务写在同一事务内落库）
CREATE TABLE IF NOT EXISTS idempotent_requests (
    key           TEXT PRIMARY KEY,
    response_json TEXT NOT NULL,
    created_at     TEXT NOT NULL
);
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
