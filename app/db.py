"""SQLite 访问封装。核心与插件共用同一个数据库文件，插件表名请以插件 id 为前缀。"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Iterable

CORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS channels(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  type TEXT NOT NULL,
  config TEXT NOT NULL DEFAULT '{}',
  sources TEXT NOT NULL DEFAULT '',      -- 只接收这些来源的消息，逗号分隔；空 = 全部
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS push_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at TEXT NOT NULL,
  source TEXT NOT NULL,
  title TEXT NOT NULL,
  content TEXT NOT NULL,
  channel TEXT NOT NULL,
  ok INTEGER NOT NULL,
  detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_push_log_created ON push_log(created_at);
-- 一次性投递去重表：同一个 key 只成功推送一次，失败会有限次重试
CREATE TABLE IF NOT EXISTS delivery_keys(
  key TEXT PRIMARY KEY,
  attempts INTEGER NOT NULL DEFAULT 0,
  done INTEGER NOT NULL DEFAULT 0,
  last_try TEXT NOT NULL
);
-- 在后台自定义的通道类型（JSON 描述），同名时覆盖内置预设
CREATE TABLE IF NOT EXISTS channel_types(
  type TEXT PRIMARY KEY,
  spec TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""


class Database:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
        self.executescript(CORE_SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        cols = {r["name"] for r in self.query("PRAGMA table_info(push_log)")}
        if "msg_id" not in cols:  # 同一条消息发往多个通道时共享 msg_id，看板按消息计数
            self.execute("ALTER TABLE push_log ADD COLUMN msg_id TEXT")
        self.execute("CREATE INDEX IF NOT EXISTS idx_push_log_msg ON push_log(msg_id)")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def query(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with closing(self._connect()) as conn:
            return conn.execute(sql, tuple(args)).fetchall()

    def one(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Row | None:
        rows = self.query(sql, args)
        return rows[0] if rows else None

    def execute(self, sql: str, args: Iterable[Any] = ()) -> int:
        """执行写操作，返回 lastrowid。"""
        with closing(self._connect()) as conn, conn:
            return conn.execute(sql, tuple(args)).lastrowid

    def executemany(self, sql: str, rows: Iterable[Iterable[Any]]) -> None:
        with closing(self._connect()) as conn, conn:
            conn.executemany(sql, [tuple(r) for r in rows])

    def executescript(self, script: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.executescript(script)

    # ---- settings KV ----
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
