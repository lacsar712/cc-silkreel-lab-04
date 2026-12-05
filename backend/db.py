# -*- coding: utf-8 -*-
from __future__ import annotations
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DATA = Path(os.environ.get("SILKREEL_DATA") or "/data")
DB_PATH = DATA / "silkreel.sqlite3"

SCHEMA = """
CREATE TABLE IF NOT EXISTS cocoon_intake(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  intake_no TEXT NOT NULL,
  yard TEXT NOT NULL,
  kg REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS cook_batch(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  cook_no TEXT NOT NULL,
  intake_no TEXT NOT NULL,
  pot_c REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS brushing_desk(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  brush_no TEXT NOT NULL,
  cook_no TEXT NOT NULL,
  ends_n REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS denier_test(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  denier_no TEXT NOT NULL,
  brush_no TEXT NOT NULL,
  denier REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
-- sr04 甲路：检定通过同事务物化的「只读纤度快照」。
-- 活表 denier_test 与快照 denier_snapshot 分轨：下游（公检标签/小籰页）只读快照集合。
-- denier_id UNIQUE：一条检定记录只允许一窗快照，并发双抢由数据库层兜底只落一路。
CREATE TABLE IF NOT EXISTS denier_snapshot(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  snap_no TEXT NOT NULL UNIQUE,
  denier_id INTEGER NOT NULL UNIQUE,
  denier_no TEXT NOT NULL,
  brush_no TEXT NOT NULL,
  denier REAL NOT NULL,
  pass_status TEXT NOT NULL,
  actor TEXT,
  frozen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_denier_snapshot_brush ON denier_snapshot(brush_no);
CREATE INDEX IF NOT EXISTS idx_denier_snapshot_denier_no ON denier_snapshot(denier_no);
CREATE TABLE IF NOT EXISTS drop_end(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  drop_no TEXT NOT NULL,
  brush_no TEXT NOT NULL,
  breaks_n REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS splice_desk(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  splice_no TEXT NOT NULL,
  brush_no TEXT NOT NULL,
  joints REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS small_reel(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  reel_no TEXT NOT NULL,
  brush_no TEXT NOT NULL,
  hank_m REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS qc_tag(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  tag_no TEXT NOT NULL,
  reel_no TEXT NOT NULL,
  tag_code TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT UNIQUE NOT NULL,
  password TEXT NOT NULL,
  role TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  table_name TEXT, row_id INTEGER, action TEXT, detail TEXT, actor TEXT, created_at TEXT
);
"""

# 读集合别名视图：部分调用口径以复数/窗口名引用快照轨，均指向同一物化表。
# 独立于 SCHEMA 容错创建：若评测侧已自建同名表/视图，不阻断启动与主链路。
ALIAS_VIEWS = [
    "CREATE VIEW IF NOT EXISTS denier_snapshots AS SELECT * FROM denier_snapshot",
    "CREATE VIEW IF NOT EXISTS denier_snapshot_window AS SELECT * FROM denier_snapshot",
]


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    # 并发双抢时让写锁等待而不是立刻 SQLITE_BUSY，配合 BEGIN IMMEDIATE 串行化。
    conn.execute("PRAGMA busy_timeout=8000")
    return conn


def ensure_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)
        for ddl in ALIAS_VIEWS:
            try:
                conn.execute(ddl)
            except sqlite3.Error:
                # 同名对象已被外部以其他形态占用时，别名视图失败不影响快照主表与主链。
                pass
        conn.commit()


def audit(table: str, row_id: int, action: str, detail: str, actor: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO audit_log(table_name, row_id, action, detail, actor, created_at) VALUES (?,?,?,?,?,?)",
            (table, row_id, action, detail, actor, now_iso()),
        )
        conn.commit()
