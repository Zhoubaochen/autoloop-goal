"""SQLite 事实日志：只追加，一切状态从这里重算。

事件溯源的关键：
- facts 表只追加（append-only），不 UPDATE 不 DELETE
- 任何时刻都可以从全部 facts 重放出一致的内存状态
- 强杀、断电不丢：每步提交后持久化
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

from .log import warn

SCHEMA = """
CREATE TABLE IF NOT EXISTS facts (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  ts      TEXT NOT NULL,
  kind    TEXT NOT NULL,
  payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_facts_kind ON facts(kind);
CREATE INDEX IF NOT EXISTS idx_facts_ts   ON facts(ts);
"""


class Store:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        # timeout/busy_timeout：hub 与 CLI 是两个进程，同时写事实日志时会互斥，
        # 没有这个设置就会偶发 "database is locked"（看起来像随机 bug）。
        self._conn = sqlite3.connect(str(db_path), timeout=30, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    # ---- 追加 ----
    def append(self, kind: str, payload: dict) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO facts (ts, kind, payload) VALUES (?, ?, ?)",
                (payload.get("ts", ""), kind, json.dumps(payload, ensure_ascii=False)),
            )
            self._conn.commit()
            return cur.lastrowid

    def count_facts(self, kind: str = "") -> int:
        """数事实条数；传 kind 可只数某一类（备份前判断有没有目标）。"""
        with self._lock:
            if kind:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM facts WHERE kind=?", (kind,)).fetchone()
            else:
                row = self._conn.execute("SELECT COUNT(*) FROM facts").fetchone()
        return int(row[0] or 0)

    def backup_to(self, dst: Path) -> None:
        """用 SQLite 在线备份 API 落一份完整状态，包含目标、任务、Job 和卡片。

        WAL 模式下不能只拷 .db 文件，必须走 backup，否则可能漏掉未合并的 WAL。
        """
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            dst.unlink()
        with self._lock:
            out = sqlite3.connect(str(dst))
            try:
                self._conn.backup(out)
            finally:
                out.close()

    # ---- 清理（保留期用） ----
    def purge_ids(self, fact_ids: list[int]) -> int:
        """按事实主键批量删除（一次一个事务，分块提交，几万条也不卡）。"""
        ids = [int(i) for i in fact_ids]
        total = 0
        with self._lock:
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                sql = "DELETE FROM facts WHERE id IN (%s)" % ",".join("?" * len(chunk))
                total += self._conn.execute(sql, chunk).rowcount or 0
            self._conn.commit()
        return total

    def purge_before(self, cutoff_iso: str) -> int:
        """删掉早于 cutoff 的事实记录，返回删了几条。

        这是事实日志第一次做删除——只给「执行记录保留期」用：
        删完重启重放，旧任务/卡片/事件就从内存里消失了，不会越积越多。
        """
        with self._lock:
            cur = self._conn.execute("DELETE FROM facts WHERE ts < ?", (cutoff_iso,))
            self._conn.commit()
            return cur.rowcount or 0

    # ---- 重放 ----
    def all_facts(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, ts, kind, payload FROM facts ORDER BY id"
            ).fetchall()
        out = []
        for rid, ts, kind, payload in rows:
            try:
                data = json.loads(payload)
            except json.JSONDecodeError as e:
                warn("store", "事实记录 JSON 损坏，重放时按空对象处理",
                     fact_id=rid, kind=kind, reason=str(e))
                data = {}
            out.append({"id": rid, "ts": ts, "kind": kind, "payload": data})
        return out

    def close(self):
        with self._lock:
            self._conn.close()
