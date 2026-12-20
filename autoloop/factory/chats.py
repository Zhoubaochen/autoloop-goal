"""会话记忆：一句句话攒成一段对话，关掉页面也不丢。

单独一个 sqlite（home/chat.sqlite3），不动工单和事实日志：聊天记录是"人说了什么、
系统回了什么"，跟工单状态没有一致性要求，混进 facts 只会让重放变慢。

两件事在这里解决：
- 存：谁说的、说了什么、动了哪些动作，按时间排好，刷新页面还在。
- 记：把最近几轮取出来喂回提示词，人才能说「这个单子」，而不是每句都报一遍 id。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
  id      TEXT PRIMARY KEY,
  title   TEXT,
  agent   TEXT,
  actor   TEXT,
  created TEXT,
  updated TEXT
);
CREATE TABLE IF NOT EXISTS messages (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id TEXT NOT NULL,
  role    TEXT NOT NULL,
  content TEXT NOT NULL,
  meta    TEXT,
  ts      TEXT,
  dur     REAL
);
CREATE INDEX IF NOT EXISTS idx_msg_chat ON messages(chat_id, id);
"""

# 喂回提示词时最多带几轮（一问一答算一轮）：太长会让命令行 Agent 的提示词臃肿，
# 太短又记不住「这个」「它」指的是上一句里的东西。
HISTORY_TURNS = 6


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _title_of(text: str, limit: int = 24) -> str:
    one = " ".join(str(text or "").split())
    return (one[:limit] + "…") if len(one) > limit else (one or "新会话")


class ChatStore:
    """会话与消息。一个进程一份连接，写操作串行（sqlite 的写锁很便宜）。"""

    def __init__(self, db_path: Path | str):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.executescript(SCHEMA)
        self._migrate()
        self._conn.commit()

    def _migrate(self) -> None:
        """老库补列：dur 是后加的「这一轮 Agent 答了多久」，缺了整表就会 INSERT 失败。"""
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(messages)")}
        if "dur" not in cols:
            self._conn.execute("ALTER TABLE messages ADD COLUMN dur REAL")

    # ---------- 会话 ----------
    def create(self, title: str = "", agent: str = "", actor: str = "local") -> dict:
        cid = "c" + uuid.uuid4().hex[:12]
        ts = _now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO chats (id,title,agent,actor,created,updated) VALUES (?,?,?,?,?,?)",
                (cid, title or "新会话", agent or "", actor or "", ts, ts))
            self._conn.commit()
        return {"id": cid, "title": title or "新会话", "agent": agent or "",
                "actor": actor or "", "created": ts, "updated": ts, "count": 0}

    def exists(self, cid: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM chats WHERE id=?", (str(cid or ""),)).fetchone()
        return bool(row)

    def list(self, actor: str = "", limit: int = 50) -> list[dict]:
        sql = ("SELECT c.*, (SELECT COUNT(*) FROM messages m WHERE m.chat_id=c.id) AS count "
               "FROM chats c")
        args: tuple = ()
        if actor:
            sql += " WHERE c.actor=?"
            args = (actor,)
        # 时间戳只到秒：同一秒里建的两段会话靠 rowid 兜底，不然顺序随缘
        sql += " ORDER BY c.updated DESC, c.rowid DESC LIMIT ?"
        with self._lock:
            rows = self._conn.execute(sql, args + (int(limit),)).fetchall()
        return [dict(r) for r in rows]

    def get(self, cid: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM chats WHERE id=?", (str(cid or ""),)).fetchone()
        return dict(row) if row else None

    def rename(self, cid: str, title: str) -> bool:
        with self._lock:
            cur = self._conn.execute("UPDATE chats SET title=?, updated=? WHERE id=?",
                                     (str(title or "新会话")[:60], _now(), str(cid or "")))
            self._conn.commit()
        return bool(cur.rowcount)

    def delete(self, cid: str) -> bool:
        with self._lock:
            self._conn.execute("DELETE FROM messages WHERE chat_id=?", (str(cid or ""),))
            cur = self._conn.execute("DELETE FROM chats WHERE id=?", (str(cid or ""),))
            self._conn.commit()
        return bool(cur.rowcount)

    # ---------- 消息 ----------
    def append(self, cid: str, role: str, content: str, meta: str = "",
               dur: float | None = None) -> dict:
        ts = _now()
        sec = round(float(dur), 2) if dur is not None else None
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO messages (chat_id,role,content,meta,ts,dur) VALUES (?,?,?,?,?,?)",
                (str(cid or ""), str(role or ""), str(content or ""), str(meta or ""), ts, sec))
            self._conn.execute("UPDATE chats SET updated=? WHERE id=?", (ts, str(cid or "")))
            # 第一句话当标题：列表里一眼能认出这段聊的是什么事
            if role == "user":
                row = self._conn.execute(
                    "SELECT title FROM chats WHERE id=?", (str(cid or ""),)).fetchone()
                if row and (row["title"] in ("", "新会话")):
                    self._conn.execute("UPDATE chats SET title=? WHERE id=?",
                                       (_title_of(content), str(cid or "")))
            self._conn.commit()
            mid = cur.lastrowid
        return {"id": mid, "role": role, "content": content, "meta": meta, "ts": ts, "dur": sec}

    def messages(self, cid: str, limit: int = 0) -> list[dict]:
        sql = "SELECT id,role,content,meta,ts,dur FROM messages WHERE chat_id=? ORDER BY id"
        args: tuple = (str(cid or ""),)
        if limit:
            sql = ("SELECT * FROM (SELECT id,role,content,meta,ts,dur FROM messages "
                   "WHERE chat_id=? ORDER BY id DESC LIMIT ?) ORDER BY id")
            args = (str(cid or ""), int(limit))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def message(self, cid: str, mid: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id,role,content,meta,ts,dur FROM messages WHERE chat_id=? AND id=?",
                (str(cid or ""), int(mid))).fetchone()
        return dict(row) if row else None

    def update_message(self, cid: str, mid: int, content: str) -> dict | None:
        """改一句已经发出去的话：编辑用户消息后重发就靠它。"""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE messages SET content=? WHERE chat_id=? AND id=?",
                (str(content or ""), str(cid or ""), int(mid)))
            if cur.rowcount:
                self._conn.execute("UPDATE chats SET updated=? WHERE id=?", (_now(), str(cid or "")))
            self._conn.commit()
        return self.message(cid, mid) if cur.rowcount else None

    def truncate_after(self, cid: str, mid: int, include: bool = False) -> int:
        """从这个位置往后截断：重新生成答复、编辑后重发都要先把旧的删掉。

        include=True 连同这条一起删（重生成时删掉那条旧回答），False 只删它之后的。
        """
        op = ">=" if include else ">"
        with self._lock:
            cur = self._conn.execute(
                f"DELETE FROM messages WHERE chat_id=? AND id {op} ?",
                (str(cid or ""), int(mid)))
            self._conn.execute("UPDATE chats SET updated=? WHERE id=?", (_now(), str(cid or "")))
            self._conn.commit()
        return int(cur.rowcount or 0)

    def history(self, cid: str, turns: int = HISTORY_TURNS) -> list[dict]:
        """最近几轮，喂回提示词用。只取一问一答，动作细节不带（那是给页面看的）。"""
        if not cid:
            return []
        rows = self.messages(cid, limit=max(2, int(turns) * 2))
        return [{"role": r["role"], "content": r["content"]} for r in rows
                if r["role"] in ("user", "bot") and str(r["content"] or "").strip()]

    def dumps_meta(self, meta) -> str:
        """meta 允许传 dict / list，统一存成 JSON 串；空就存空串。"""
        if not meta:
            return ""
        if isinstance(meta, str):
            return meta
        return json.dumps(meta, ensure_ascii=False)
