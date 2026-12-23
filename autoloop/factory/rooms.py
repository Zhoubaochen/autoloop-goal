"""频道：一堆人 + 一个 Agent 的公开房间。

和「会话」的区别只有两条，但都很硬：
- 一堆人说话时，只有 @Agent 才让它动手；不 @ 就是纯聊天，不进队列、不扣额度。
- @ 了的排一条队，一个跑完再跑下一个，结果贴回原来那句话下面。

所以这里只需要三张表：房间、房间里的消息、队列。聊天内容不进审计（那是业务数据，
不是「谁改了配置」），审计只记建房间/删房间/改设置这类动手。
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from autoloop.log import warn

SCHEMA = """
CREATE TABLE IF NOT EXISTS rooms (
  id      TEXT PRIMARY KEY,
  name    TEXT NOT NULL,
  topic   TEXT,
  only_at INTEGER DEFAULT 1,
  project TEXT,
  created TEXT,
  by      TEXT
);
CREATE TABLE IF NOT EXISTS room_msgs (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  room     TEXT NOT NULL,
  role     TEXT NOT NULL,
  who      TEXT,
  content  TEXT NOT NULL,
  meta     TEXT,
  ts       TEXT,
  dur      REAL,
  reply_to INTEGER DEFAULT 0,
  qid      INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_room_msgs ON room_msgs(room, id);
CREATE TABLE IF NOT EXISTS room_queue (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  room    TEXT NOT NULL,
  msg_id  INTEGER DEFAULT 0,
  who     TEXT,
  text    TEXT,
  status  TEXT DEFAULT 'queued',
  created TEXT,
  started TEXT,
  ended   TEXT,
  error   TEXT
);
CREATE INDEX IF NOT EXISTS idx_room_queue ON room_queue(room, status, id);
-- 回应：一个人对一条消息只能表一次态，再点就是撤掉
CREATE TABLE IF NOT EXISTS room_reacts (
  room  TEXT NOT NULL,
  msg   INTEGER NOT NULL,
  who   TEXT NOT NULL,
  kind  TEXT NOT NULL,
  ts    TEXT,
  PRIMARY KEY (room, msg, who, kind)
);
CREATE INDEX IF NOT EXISTS idx_room_reacts ON room_reacts(room, msg);
-- 置顶：钉在频道头的那几条结论，只记「哪条被谁钉的」，正文还在 room_msgs 里
CREATE TABLE IF NOT EXISTS room_pins (
  room TEXT NOT NULL,
  msg  INTEGER NOT NULL,
  by   TEXT,
  ts   TEXT,
  PRIMARY KEY (room, msg)
);
-- 邀请：别的机器凭这串不可猜的 code 加入本机这个频道（A 端）
CREATE TABLE IF NOT EXISTS room_invites (
  code    TEXT PRIMARY KEY,
  room    TEXT NOT NULL,
  bot     TEXT,
  by      TEXT,
  created TEXT,
  expires TEXT,
  revoked INTEGER DEFAULT 0,
  bound   TEXT,
  bound_at TEXT
);
-- 本机身份：一张邀请只认第一台来报到的机器，靠这串 uuid 认出「还是同一台」
CREATE TABLE IF NOT EXISTS room_kv (
  k TEXT PRIMARY KEY,
  v TEXT
);
-- 成员：进过这个频道的人。说过话、点开看一眼都算——面板要回答的是「谁在这儿」，
-- 不是「谁发过言」，光靠 room_msgs 聚合答不了这个问题。
CREATE TABLE IF NOT EXISTS room_members (
  room  TEXT NOT NULL,
  who   TEXT NOT NULL,
  first TEXT,
  seen  TEXT,
  seen_at INTEGER DEFAULT 0,
  PRIMARY KEY (room, who)
);
-- 远端成员：哪个频道里挂着谁家的 bot（A 端）
CREATE TABLE IF NOT EXISTS room_bots (
  room   TEXT NOT NULL,
  name   TEXT NOT NULL,
  url    TEXT,
  invite TEXT,
  joined TEXT,
  seen   TEXT,
  PRIMARY KEY (room, name)
);
"""

# 「@Agent」「@agent」「＠Agent」都算叫它；@Agent 后面跟的才是活。
# 前面不能紧挨着字母数字（否则 someone@agent.com 这种邮箱会被当成喊人）。
AT_AGENT = re.compile(r"(?<![\w.])[@＠]\s*(?:agent|助手|豆包)", re.I)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _clean(text: str) -> str:
    """去掉 @Agent 这个称呼本身，剩下的才是它要干的事。"""
    return " ".join(AT_AGENT.sub(" ", str(text or "")).split()).strip()


class RoomStore:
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
        """老库补列：rooms.project 是后加的（这个频道的 Agent 在哪个项目目录里干活）。"""
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(rooms)")}
        if "project" not in cols:
            self._conn.execute("ALTER TABLE rooms ADD COLUMN project TEXT")
        # 补列之前的老房间是 NULL，页面拿到 None 会当成「有个叫 None 的项目」
        self._conn.execute("UPDATE rooms SET project='' WHERE project IS NULL")
        # 跨服务频道：federated=1 表示「这是一个别人机器上频道在本地的镜子」，
        # 本地只读它们、不自己拉 Agent；remote_url/code/bot 是回去的路和身份。
        for col, ddl in (("federated", "INTEGER DEFAULT 0"),
                         ("remote_url", "TEXT"), ("remote_code", "TEXT"),
                         ("remote_bot", "TEXT"), ("cursor", "INTEGER DEFAULT 0"),
                         # 对面那个频道绑的项目叫什么：只带名字、不带路径，
                         # B 这边要靠它告诉人「对面在哪个项目里干活，这台机器上没有」
                         ("remote_project", "TEXT"),
                         # 对面把我们踢了 / 频道没了：B 端要知道自己已经说不上话了
                         ("remote_state", "TEXT")):
            if col not in cols:
                self._conn.execute(f"ALTER TABLE rooms ADD COLUMN {col} {ddl}")
        self._conn.execute("UPDATE rooms SET federated=0 WHERE federated IS NULL")
        self._conn.execute("UPDATE rooms SET cursor=0 WHERE cursor IS NULL")
        icols = {r["name"] for r in self._conn.execute("PRAGMA table_info(room_invites)")}
        for col, ddl in (("bound", "TEXT"), ("bound_at", "TEXT")):
            if col not in icols:
                self._conn.execute(f"ALTER TABLE room_invites ADD COLUMN {col} {ddl}")
        # 队列要记得这条是排给哪个 Agent 的：一个频道里可能既有本机 Agent，也有远端 bot
        qcols = {r["name"] for r in self._conn.execute("PRAGMA table_info(room_queue)")}
        if "agent" not in qcols:
            self._conn.execute("ALTER TABLE room_queue ADD COLUMN agent TEXT")

    # ---------- 房间 ----------
    def create(self, name: str, topic: str = "", by: str = "", only_at: bool = True,
               project: str = "") -> dict:
        rid = "r" + uuid.uuid4().hex[:10]
        ts = _now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO rooms (id,name,topic,only_at,project,created,by) "
                "VALUES (?,?,?,?,?,?,?)",
                (rid, str(name or "新频道")[:40], str(topic or "")[:80],
                 1 if only_at else 0, str(project or ""), ts, str(by or "")))
            self._conn.commit()
        return self.get(rid) or {}

    def list(self) -> list[dict]:
        sql = ("SELECT r.*, "
               "(SELECT COUNT(*) FROM room_msgs m WHERE m.room=r.id) AS msgs, "
               "(SELECT COUNT(*) FROM room_queue q WHERE q.room=r.id AND q.status IN "
               "  ('queued','running')) AS pending, "
               "(SELECT MAX(id) FROM room_msgs m WHERE m.room=r.id) AS last "
               "FROM rooms r ORDER BY last DESC, r.rowid ASC")
        with self._lock:
            rows = self._conn.execute(sql).fetchall()
        return [dict(r) for r in rows]

    def get(self, rid: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM rooms WHERE id=?", (str(rid or ""),)).fetchone()
        return dict(row) if row else None

    def update(self, rid: str, name: str | None = None, topic: str | None = None,
               only_at: bool | None = None, project: str | None = None) -> dict | None:
        sets, args = [], []
        if name is not None:
            sets.append("name=?")
            args.append(str(name)[:40])
        if topic is not None:
            sets.append("topic=?")
            args.append(str(topic)[:80])
        if only_at is not None:
            sets.append("only_at=?")
            args.append(1 if only_at else 0)
        if project is not None:
            sets.append("project=?")
            args.append(str(project or ""))
        if not sets:
            return self.get(rid)
        args.append(str(rid or ""))
        with self._lock:
            self._conn.execute("UPDATE rooms SET " + ",".join(sets) + " WHERE id=?", tuple(args))
            self._conn.commit()
        return self.get(rid)

    def delete(self, rid: str) -> bool:
        with self._lock:
            self._conn.execute("DELETE FROM room_msgs WHERE room=?", (str(rid or ""),))
            self._conn.execute("DELETE FROM room_queue WHERE room=?", (str(rid or ""),))
            self._conn.execute("DELETE FROM room_reacts WHERE room=?", (str(rid or ""),))
            self._conn.execute("DELETE FROM room_pins WHERE room=?", (str(rid or ""),))
            self._conn.execute("DELETE FROM room_bots WHERE room=?", (str(rid or ""),))
            self._conn.execute("DELETE FROM room_members WHERE room=?", (str(rid or ""),))
            self._conn.execute("DELETE FROM room_invites WHERE room=?", (str(rid or ""),))
            cur = self._conn.execute("DELETE FROM rooms WHERE id=?", (str(rid or ""),))
            self._conn.commit()
        return bool(cur.rowcount)

    # ---------- 消息 ----------
    def append(self, rid: str, role: str, content: str, who: str = "", meta: str = "",
               dur: float | None = None, reply_to: int = 0, qid: int = 0,
               ts: str | None = None) -> dict:
        # ts 由调用方给：镜像频道要把对面那条消息的原始时间搬过来，
        # 否则一屏历史全显示「拉到的那一刻」，看着像同时说的。
        ts = str(ts or "").strip() or _now()
        sec = round(float(dur), 2) if dur is not None else None
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO room_msgs (room,role,who,content,meta,ts,dur,reply_to,qid) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (str(rid or ""), str(role or "user"), str(who or ""), str(content or ""),
                 str(meta or ""), ts, sec, int(reply_to or 0), int(qid or 0)))
            self._conn.commit()
            mid = cur.lastrowid
        return {"id": mid, "room": rid, "role": role, "who": who, "content": content,
                "meta": meta, "ts": ts, "dur": sec, "reply_to": reply_to, "qid": qid}

    def messages(self, rid: str, after: int = 0, limit: int = 0) -> list[dict]:
        where = "FROM room_msgs WHERE room=?"
        args: list = [str(rid or "")]
        if after:
            where += " AND id > ?"
            args.append(int(after))
        sql = "SELECT * %s ORDER BY id" % where
        if limit:
            sql = ("SELECT * FROM (SELECT * %s ORDER BY id DESC LIMIT ?) ORDER BY id" % where)
            args.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, tuple(args)).fetchall()
        return [dict(r) for r in rows]

    def messages_after(self, rid: str, after: int = 0, limit: int = 200) -> list[dict]:
        """从 after 往后按 id 升序取至多 limit 条——跨服务同步专用。

        `messages(limit=)` 取的是「最新的 N 条」，用它做同步，积压超过 N 条时
        中间那段会被跳过而且没人知道。这里改成从头往后取，取不完下次接着取。
        """
        sql = "SELECT * FROM room_msgs WHERE room=? AND id > ? ORDER BY id LIMIT ?"
        with self._lock:
            rows = self._conn.execute(
                sql, (str(rid or ""), int(after or 0), max(1, int(limit or 200)))).fetchall()
        return [dict(r) for r in rows]

    def people(self, rid: str, limit: int = 60) -> list[dict]:
        """在这个频道说过话的人，按最后一次说话排。

        成员面板要的是「谁在这儿」，不是「谁此刻在线」，所以只按发言算；
        Agent 的回答在 role='bot' 里，不算人。没有 who 的老消息跳过。
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT who, MAX(id) AS last FROM room_msgs "
                "WHERE room=? AND role='user' AND COALESCE(who,'')<>'' "
                "GROUP BY who ORDER BY last DESC LIMIT ?",
                (str(rid or ""), int(limit))).fetchall()
        return [{"name": str(r["who"]), "last": int(r["last"] or 0)} for r in rows]

    def join(self, rid: str, who: str) -> dict:
        """进来就算成员：说过话的、只是点开看的，都记一笔。

        只记「来过」和「最后一次露面」，不记访问日志——成员面板要的是名单，不是流水。
        """
        name = str(who or "").strip()
        if not name:
            return {}
        ts = _now()
        stamp = time.time_ns() // 1000      # 秒只到秒位，同一秒里两个人进来就分不出先后
        with self._lock:
            self._conn.execute(
                "INSERT INTO room_members (room,who,first,seen,seen_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(room,who) DO UPDATE SET seen=excluded.seen, "
                "seen_at=excluded.seen_at",
                (str(rid or ""), name, ts, ts, stamp))
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM room_members WHERE room=? AND who=?",
                (str(rid or ""), name)).fetchone()
        return dict(row) if row else {}

    def members(self, rid: str, limit: int = 80) -> list[dict]:
        """这个频道里的人，最近露面的在前。老库没有成员记录，用发言补齐。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT who, first, seen FROM room_members WHERE room=? "
                "ORDER BY seen_at DESC, who LIMIT ?",
                (str(rid or ""), int(limit))).fetchall()
        return [{"name": str(r["who"]), "first": r["first"] or "", "seen": r["seen"] or ""}
                for r in rows]

    def agent_name(self, rid: str) -> str:
        """这个频道是哪个 Agent 在答：镜子频道是远端那个 bot，本地频道是本机 Agent。"""
        row = self.get(rid) or {}
        if int(row.get("federated") or 0) and str(row.get("remote_bot") or "").strip():
            return str(row["remote_bot"]).strip()
        return "Agent"

    def message(self, rid: str, mid: int) -> dict | None:
        """取一条消息：引用时要核对「引的那句真在这个频道里」，还要它的原文。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM room_msgs WHERE room=? AND id=?",
                (str(rid or ""), int(mid))).fetchone()
        return dict(row) if row else None

    def history(self, rid: str, turns: int = 6) -> list[dict]:
        rows = self.messages(rid, limit=max(2, int(turns) * 2))
        return [{"role": "user" if r["role"] == "user" else "bot", "content": r["content"]}
                for r in rows if str(r["content"] or "").strip()]

    # ---------- 回应：看过 / 已办 / 想法 ----------
    def react(self, rid: str, mid: int, who: str, kind: str) -> list[dict]:
        """同一个人同一种表态再点一次就是撤掉。返回这条消息最新的回应统计。"""
        kind = str(kind or "").strip()[:12]
        who = str(who or "").strip()[:40]
        if not kind or not who:
            return self.reacts_of(rid, [mid], who).get(int(mid), [])
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM room_reacts WHERE room=? AND msg=? AND who=? AND kind=?",
                (str(rid or ""), int(mid), who, kind)).fetchone()
            if row:
                self._conn.execute(
                    "DELETE FROM room_reacts WHERE room=? AND msg=? AND who=? AND kind=?",
                    (str(rid or ""), int(mid), who, kind))
            else:
                self._conn.execute(
                    "INSERT INTO room_reacts (room,msg,who,kind,ts) VALUES (?,?,?,?,?)",
                    (str(rid or ""), int(mid), who, kind, _now()))
            self._conn.commit()
        return self.reacts_of(rid, [mid], who).get(int(mid), [])

    def reacts_of(self, rid: str, mids: list[int], me: str = "") -> dict:
        """{消息号: [{kind, n, mine}]}：只算这页看得到的消息。"""
        ids = [int(m) for m in (mids or []) if int(m or 0)]
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        sql = ("SELECT msg, kind, who FROM room_reacts WHERE room=? AND msg IN (%s)" % marks)
        with self._lock:
            rows = self._conn.execute(sql, tuple([str(rid or "")] + ids)).fetchall()
        out: dict[int, dict] = {}
        for r in rows:
            by_kind = out.setdefault(int(r["msg"]), {})
            box = by_kind.setdefault(str(r["kind"]), {"kind": str(r["kind"]), "n": 0,
                                                     "mine": False, "who": []})
            box["n"] += 1
            box["who"].append(str(r["who"] or ""))
            if me and str(r["who"] or "") == me:
                box["mine"] = True
        return {mid: sorted(v.values(), key=lambda x: -x["n"]) for mid, v in out.items()}

    # ---------- 置顶：钉在频道头的那几条 ----------
    def pin(self, rid: str, mid: int, by: str = "") -> bool:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO room_pins (room,msg,by,ts) VALUES (?,?,?,?)",
                (str(rid or ""), int(mid), str(by or "")[:40], _now()))
            self._conn.commit()
        return True

    def unpin(self, rid: str, mid: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM room_pins WHERE room=? AND msg=?",
                                     (str(rid or ""), int(mid)))
            self._conn.commit()
        return bool(cur.rowcount)

    def pins(self, rid: str) -> list[dict]:
        """钉住的那几条：连原文一起给，页面不用再问一次。"""
        sql = ("SELECT p.msg, p.by, p.ts, m.role, m.who, m.content FROM room_pins p "
               "JOIN room_msgs m ON m.id = p.msg AND m.room = p.room "
               "WHERE p.room=? ORDER BY p.ts DESC, p.msg DESC")
        with self._lock:
            rows = self._conn.execute(sql, (str(rid or ""),)).fetchall()
        return [dict(r) for r in rows]

    # ---------- 队列 ----------
    def queue_add(self, rid: str, msg_id: int, who: str, text: str,
                  agent: str = "") -> dict:
        """排一条给某个 Agent 的活。agent 记的是「谁来干」，面板据此分开显示。"""
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO room_queue (room,msg_id,who,text,status,created,agent) "
                "VALUES (?,?,?,?,'queued',?,?)",
                (str(rid or ""), int(msg_id or 0), str(who or ""), str(text or ""),
                 _now(), str(agent or "")))
            self._conn.commit()
            qid = cur.lastrowid
        return self.queue_item(qid) or {}

    def queue_item(self, qid: int) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM room_queue WHERE id=?",
                                     (int(qid),)).fetchone()
        return dict(row) if row else None

    def queue_list(self, rid: str, live_only: bool = False) -> list[dict]:
        sql = "SELECT * FROM room_queue WHERE room=?"
        if live_only:
            sql += " AND status IN ('queued','running')"
        sql += " ORDER BY id"
        with self._lock:
            rows = self._conn.execute(sql, (str(rid or ""),)).fetchall()
        # 老数据没有 agent 列：那个频道谁答就写谁，本机 Agent 还是远端那个 bot
        default = self.agent_name(rid)
        out = []
        for r in rows:
            item = dict(r)
            if not str(item.get("agent") or "").strip():
                item["agent"] = default
            out.append(item)
        return out

    def queue_position(self, qid: int) -> int:
        """前面还有几条：正在跑的那条也算一条。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM room_queue "
                "WHERE status IN ('queued','running') AND id < ?",
                (int(qid),)).fetchone()
        return int((row["n"] if row else 0) or 0)

    def queue_claim(self) -> dict | None:
        """取一条来跑：全局串行，同一个 Agent 一次只干一件事。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM room_queue WHERE status='running' LIMIT 1").fetchone()
            if row:
                return None
            row = self._conn.execute(
                "SELECT * FROM room_queue WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
            if not row:
                return None
            self._conn.execute("UPDATE room_queue SET status='running', started=? WHERE id=?",
                               (_now(), row["id"]))
            self._conn.commit()
            item = dict(row)
        item["status"] = "running"
        return item

    def queue_finish(self, qid: int, status: str = "done", error: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE room_queue SET status=?, ended=?, error=? WHERE id=?",
                (str(status or "done"), _now(), str(error or "")[:400], int(qid)))
            self._conn.commit()

    def reset_stale(self) -> int:
        """进程启动时清一次：上一轮进程死掉留下的 running 是僵尸，不清就永远卡着队列。"""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE room_queue SET status='error', ended=?, error=? WHERE status='running'",
                (_now(), "服务重启，这条没跑完"))
            self._conn.commit()
        return int(cur.rowcount or 0)

    def queue_cancel(self, qid: int) -> bool:
        """撤掉一条还没开跑的：跑起来的不能从这儿撤（那是 Agent 的终止）。"""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE room_queue SET status='cancelled', ended=? WHERE id=? AND status='queued'",
                (_now(), int(qid)))
            self._conn.commit()
        return bool(cur.rowcount)


    # ---------- 跨服务频道：邀请、远端成员、镜子频道 ----------
    def invite(self, rid: str, bot: str = "", by: str = "", hours: int = 72) -> dict:
        """给这个频道发一张邀请：code 就是凭据，别的机器凭它加入。

        bot 是「对方接入后在这个频道里叫什么」，比如 `abc@bot`。
        """
        code = "inv-" + secrets.token_urlsafe(18).replace("-", "").replace("_", "")
        created = _now()
        expires = time.strftime("%Y-%m-%dT%H:%M:%S",
                                time.localtime(time.time() + max(1, int(hours)) * 3600))
        with self._lock:
            self._conn.execute(
                "INSERT INTO room_invites (code,room,bot,by,created,expires,revoked) "
                "VALUES (?,?,?,?,?,?,0)",
                (code, str(rid or ""), str(bot or "")[:40], str(by or "")[:40], created, expires))
            self._conn.commit()
        return {"code": code, "room": rid, "bot": str(bot or "")[:40],
                "created": created, "expires": expires}

    def invite_get(self, code: str) -> dict | None:
        """凭 code 找邀请。只认没过期、没撤销的。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM room_invites WHERE code=?", (str(code or "").strip(),)).fetchone()
        if not row:
            return None
        rec = dict(row)
        if int(rec.get("revoked") or 0):
            return None
        exp = str(rec.get("expires") or "")
        if exp and exp < _now():
            return None
        return rec

    def invites(self, rid: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM room_invites WHERE room=? AND revoked=0 "
                "ORDER BY created DESC", (str(rid or ""),)).fetchall()
        return [dict(r) for r in rows]

    def invite_revoke(self, code: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE room_invites SET revoked=1 WHERE code=?", (str(code or ""),))
            self._conn.commit()
        return bool(cur.rowcount)

    def invite_revoke_bot(self, rid: str, bot: str) -> int:
        """把这个 bot 的那几张邀请一起作废——把人请出去以后，旧链接不能再回来。"""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE room_invites SET revoked=1 WHERE room=? AND bot=? AND revoked=0",
                (str(rid or ""), str(bot or "")))
            self._conn.commit()
        return int(cur.rowcount or 0)

    def invite_claim(self, code: str, instance: str) -> str:
        """认一下这张邀请是谁在用。返回 ok / taken。

        一张邀请只服务一台机器：同一个 code 被两台机器拿去报到，两台的同名 bot
        会同时答同一句话，A 那边看到两份回答。第一台认领之后就锁给它。
        """
        inst = str(instance or "").strip()
        if not inst:
            return "ok"
        with self._lock:
            row = self._conn.execute(
                "SELECT bound FROM room_invites WHERE code=?", (str(code or ""),)).fetchone()
            if not row:
                return "taken"
            bound = str(row["bound"] or "").strip()
            if not bound:
                self._conn.execute(
                    "UPDATE room_invites SET bound=?, bound_at=? WHERE code=?",
                    (inst[:64], _now(), str(code or "")))
                self._conn.commit()
                return "ok"
            if bound == inst[:64]:
                return "ok"
            return "taken"

    # ---------- 本机小状态 ----------
    def kv_get(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT v FROM room_kv WHERE k=?", (str(key or ""),)).fetchone()
        return str(row["v"] or "") if row else default

    def kv_set(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO room_kv (k,v) VALUES (?,?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (str(key or ""), str(value or "")))
            self._conn.commit()

    def instance_id(self) -> str:
        """这台机器的身份证：第一次用时生成，之后一直用它认邀请。"""
        got = self.kv_get("instance")
        if not got:
            got = uuid.uuid4().hex
            self.kv_set("instance", got)
        return got

    def set_remote_state(self, rid: str, state: str) -> None:
        """镜子频道跟对面断了（被踢 / 频道被删）：记一笔，页面要能说清楚。"""
        with self._lock:
            self._conn.execute("UPDATE rooms SET remote_state=? WHERE id=?",
                               (str(state or ""), str(rid or "")))
            self._conn.commit()

    def federated_by(self, url: str, code: str, bot: str) -> dict | None:
        """同一张邀请重复粘进来时找回原来那间镜子，别建第二间。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM rooms WHERE federated=1 AND remote_url=? AND "
                "remote_code=? AND remote_bot=?",
                (str(url or "").rstrip("/"), str(code or ""), str(bot or ""))).fetchone()
        return dict(row) if row else None

    def bot_join(self, rid: str, name: str, url: str = "", invite: str = "") -> dict:
        """登记一个远端 bot 成员（A 端）。同一个名字再来就是刷新地址，不重复占位。"""
        ts = _now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO room_bots (room,name,url,invite,joined,seen) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(room,name) DO UPDATE SET url=excluded.url, "
                "invite=excluded.invite, seen=excluded.seen",
                (str(rid or ""), str(name or "")[:40], str(url or "")[:200],
                 str(invite or "")[:80], ts, ts))
            self._conn.commit()
        return {"room": rid, "name": str(name or "")[:40], "url": url, "joined": ts}

    def bots(self, rid: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM room_bots WHERE room=? ORDER BY joined", (str(rid or ""),)).fetchall()
        return [dict(r) for r in rows]

    def bot_touch(self, rid: str, name: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE room_bots SET seen=? WHERE room=? AND name=?",
                               (_now(), str(rid or ""), str(name or "")))
            self._conn.commit()

    def bot_leave(self, rid: str, name: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM room_bots WHERE room=? AND name=?",
                                     (str(rid or ""), str(name or "")))
            self._conn.commit()
        return bool(cur.rowcount)

    def link_remote(self, name: str, url: str, code: str, bot: str, topic: str = "",
                    remote_project: str = "") -> dict:
        """B 端：把别人的频道在本地建一个镜子。本地不跑自己的 Agent，只同步消息。"""
        rid = "f" + uuid.uuid4().hex[:10]
        ts = _now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO rooms (id,name,topic,only_at,project,created,by,federated,"
                "remote_url,remote_code,remote_bot,remote_project,cursor) "
                "VALUES (?,?,?,1,'',?,?,1,?,?,?,?,0)",
                (rid, str(name or "远端频道")[:40], str(topic or "")[:80], ts,
                 str(bot or "")[:40], str(url or "").rstrip("/"), str(code or ""),
                 str(bot or "")[:40], str(remote_project or "")[:80]))
            self._conn.commit()
        return self.get(rid) or {}

    def federated_rooms(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM rooms WHERE federated=1 ORDER BY created").fetchall()
        return [dict(r) for r in rows]

    def set_cursor(self, rid: str, cursor: int) -> None:
        with self._lock:
            self._conn.execute("UPDATE rooms SET cursor=? WHERE id=?",
                               (int(cursor or 0), str(rid or "")))
            self._conn.commit()


class RoomRunner:
    """一条守护线程：谁 @ 了 Agent，就按先后一件一件干，干完把结果贴回房间。"""

    def __init__(self, store: RoomStore, svc_factory, app=None, poll: float = 1.2):
        self.store = store
        self.svc_factory = svc_factory
        self.app = app
        self.poll = poll
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        try:
            self.store.reset_stale()
        except Exception:  # noqa: BLE001 - 清僵尸失败也要把线程起起来
            pass
        self._thread = threading.Thread(target=self._loop, name="room-runner", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _quote_of(self, room: str, mid: int) -> dict | None:
        """这条消息引用了谁：从它的 meta 里取出 {by, text}，没有就 None。"""
        if not mid:
            return None
        row = self.store.message(room, mid)
        if not row:
            return None
        raw = str(row.get("meta") or "").strip()
        if raw[:1] != "{":
            return None
        try:
            meta = json.loads(raw)
        except ValueError:
            return None
        quote = meta.get("quote") if isinstance(meta, dict) else None
        return quote if isinstance(quote, dict) and quote.get("text") else None

    def _thread_meta(self, room: str, mid: int) -> str:
        """这句话是在某条串里说的，回答也要落回同一条串——不然它跑到频道外面去了。"""
        if not mid:
            return ""
        try:
            row = self.store.message(room, mid) or {}
            raw = str(row.get("meta") or "").strip()
            if raw[:1] != "{":
                return ""
            root = json.loads(raw).get("thread")
            return json.dumps({"thread": int(root)}, ensure_ascii=False) if root else ""
        except Exception:  # noqa: BLE001 - 串信息坏了不影响回答贴出来
            return ""

    def _run_one(self, item: dict) -> None:
        from .assistant import handle

        started = time.time()
        room = str(item.get("room") or "")
        text = _clean(str(item.get("text") or ""))
        qid = int(item.get("id") or 0)
        # 这句话如果是「回某一条」，把它引用的原文一起带上：Agent 只看得到这句话，
        # 不知道「它」指的是哪句，问出来就会答非所问
        ask = text
        try:
            quoted = self._quote_of(room, int(item.get("msg_id") or 0))
        except Exception:  # noqa: BLE001 - 取引用失败不能挡住这条活
            quoted = None
        if quoted:
            ask = f"（引用{quoted.get('by') or '上一条'}：{quoted.get('text') or ''}）\n{text}"
        try:
            ctx = self.app.app_context() if self.app is not None else None
            if ctx:
                ctx.push()
            try:
                svc = self.svc_factory()
                # 这个频道绑了哪个工厂项目，就在谁的目录里干活；没绑＝默认工作区
                pid = str((self.store.get(room) or {}).get("project") or "")
                res = handle(svc, ask, pid, actor=str(item.get("who") or "local"),
                             use_agent=True, agent="",
                             history=self.store.history(room), scope="room:" + room)
            finally:
                if ctx:
                    ctx.pop()
            reply = str(res.get("reply") or res.get("message") or "（没有回答）")
            self.store.append(room, "bot", reply, who=self._reply_name(room),
                              dur=round(time.time() - started, 2),
                              meta=self._thread_meta(room, int(item.get("msg_id") or 0)),
                              reply_to=int(item.get("msg_id") or 0), qid=qid)
            self.store.queue_finish(qid, "done")
            # 镜子频道：这句话是替对面那个频道答的，得贴回去，否则 A 里的人永远看不到
            self._forward(room, reply, int(item.get("msg_id") or 0))
        except Exception as exc:  # noqa: BLE001 - 一条失败不能把整条队列弄死
            hint = str(getattr(exc, "hint", "") or "").strip()
            msg = f"这条没跑成：{exc}" + (f"\n{hint}" if hint else "")
            self.store.append(room, "bot", msg, who=self._reply_name(room),
                              dur=round(time.time() - started, 2),
                              reply_to=int(item.get("msg_id") or 0), qid=qid)
            self.store.queue_finish(qid, "error", str(exc))
            # 对面也得知道「叫了但没干成」，不然 A 那边只看到一句没人理
            self._forward(room, msg, int(item.get("msg_id") or 0))

    def _reply_name(self, room: str) -> str:
        """镜像频道里，本机 Agent 替那个 bot 说话，署名就用那个 bot 的名字（A 那边也这么显示）。"""
        row = self.store.get(room) or {}
        if int(row.get("federated") or 0) and str(row.get("remote_bot") or "").strip():
            return str(row["remote_bot"]).strip()
        return "Agent"

    def _forward(self, room: str, text: str, mid: int = 0) -> None:
        """回答贴回对面那台机器。失败了只在本地留一条提示，不重试——重试会重复贴。"""
        row = self.store.get(room) or {}
        if not int(row.get("federated") or 0):
            return
        from . import fed
        try:
            fed.push_reply(self.store, row, text, self._remote_id(room, mid))
        except Exception as exc:  # noqa: BLE001 - 回传失败不能把本地记录搞没
            hint = str(getattr(exc, "hint", "") or "").strip()
            self.store.append(room, "bot",
                              "这条没贴回对面：" + str(exc) + (f"\n{hint}" if hint else ""),
                              who="系统")
            warn("rooms", "回传远端频道失败", room=room, error=str(exc))

    def _remote_id(self, room: str, mid: int) -> int:
        """本地镜像消息 → 对面那条消息的 id（回帖要对得上原话）。"""
        if not mid:
            return 0
        row = self.store.message(room, mid) or {}
        raw = str(row.get("meta") or "")
        if raw[:1] != "{":
            return 0
        try:
            return int(json.loads(raw).get("fed_id") or 0)
        except (ValueError, TypeError):
            return 0

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                item = self.store.queue_claim()
            except Exception:  # noqa: BLE001
                item = None
            if not item:
                time.sleep(self.poll)
                continue
            self._run_one(item)
