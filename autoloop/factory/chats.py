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
  project TEXT,
  actor   TEXT,
  created TEXT,
  updated TEXT,
  agent_session TEXT,
  session_agent TEXT,
  archived_at TEXT
);
CREATE TABLE IF NOT EXISTS messages (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id TEXT NOT NULL,
  role    TEXT NOT NULL,
  content TEXT NOT NULL,
  meta    TEXT,
  ts      TEXT,
  dur     REAL,
  by      TEXT,
  pin     INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_msg_chat ON messages(chat_id, id);
"""

# 喂回提示词时最多带几轮（一问一答算一轮）：太长会让命令行 Agent 的提示词臃肿，
# 太短又记不住「这个」「它」指的是上一句里的东西。
HISTORY_TURNS = 6

# LIKE 里的 % 和 _ 是通配符：人搜「50%」时不转义会把整库都搜出来。
LIKE_ESC = {"\\": "\\\\", "%": "\\%", "_": "\\_"}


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
        """老库补列：后加的字段缺了整表 INSERT 就会失败。

        dur：这一轮 Agent 答了多久；by：说这句话是谁（IP 昵称，多人同会话时要分清）。
        """
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(messages)")}
        if "dur" not in cols:
            self._conn.execute("ALTER TABLE messages ADD COLUMN dur REAL")
        if "by" not in cols:
            self._conn.execute("ALTER TABLE messages ADD COLUMN by TEXT")
        # pin：这句被用户钉住了。钉住的话每一轮都原样带给 Agent，不参与历史压缩，
        # 也不受「只留最近 N 轮」影响——人明确说过「这句必须记着」。
        if "pin" not in cols:
            self._conn.execute("ALTER TABLE messages ADD COLUMN pin INTEGER DEFAULT 0")
        # project：这段会话把 Agent 的干活的目录绑在哪个工厂项目上；空＝用默认工作区
        ccols = {r["name"] for r in self._conn.execute("PRAGMA table_info(chats)")}
        if "project" not in ccols:
            self._conn.execute("ALTER TABLE chats ADD COLUMN project TEXT")
        # agent_session / session_agent：这段会话续的是哪台 Agent 的哪个原生会话。
        # 只有「同一台 Agent 的同一个会话」才能续，换 Agent 或换目录都得重开。
        if "agent_session" not in ccols:
            self._conn.execute("ALTER TABLE chats ADD COLUMN agent_session TEXT")
        if "session_agent" not in ccols:
            self._conn.execute("ALTER TABLE chats ADD COLUMN session_agent TEXT")
        # seg_end_id：这段会话里「已经沉淀成长期记忆」到哪条消息。
        # 安静 30 分钟后回头打开时会抽一遍，抽完把水位推到这里，避免重复抽。
        if "seg_end_id" not in ccols:
            self._conn.execute("ALTER TABLE chats ADD COLUMN seg_end_id INTEGER DEFAULT 0")
        # recall_info：上次沉淀的结果（记了几条、哪条为什么没记）。抽屉里要能看见，
        # 否则「为什么我教它的事它没记住」只能翻日志。
        if "recall_info" not in ccols:
            self._conn.execute("ALTER TABLE chats ADD COLUMN recall_info TEXT")
        # archived_at：这段会话「完事了」。空＝还活跃，有值＝收起来的时间。
        # 只是从活动列表里挪走，消息一条不删：搜索照样能搜到、点进去照样能看。
        if "archived_at" not in ccols:
            self._conn.execute("ALTER TABLE chats ADD COLUMN archived_at TEXT")
        # goal_id：这段会话是围着哪个目标开的。跟 project 不是一回事——
        # project 决定记忆作用域（单值归属），goal_id 只是「顶部钉一条目标」，随时能换。
        if "goal_id" not in ccols:
            self._conn.execute("ALTER TABLE chats ADD COLUMN goal_id TEXT")
        # parent：这段会话是从哪段会话里「发起子会话」出来的。
        # 只存一个 id，方便回去看上下文；父子关系不是容器，列表照样平铺。
        if "parent" not in ccols:
            self._conn.execute("ALTER TABLE chats ADD COLUMN parent TEXT")

        # 补列之前的老会话是 NULL，页面拿到 None 会当成「绑了个叫 None 的项目」
        self._conn.execute("UPDATE chats SET project='' WHERE project IS NULL")
        self._conn.execute("UPDATE chats SET goal_id='' WHERE goal_id IS NULL")
        self._conn.execute("UPDATE chats SET parent='' WHERE parent IS NULL")
        self._conn.execute("UPDATE chats SET agent_session='' WHERE agent_session IS NULL")
        self._conn.execute("UPDATE chats SET session_agent='' WHERE session_agent IS NULL")
        # recall_claims：谁正在给这段会话抽记忆。进程内的 set 管不了多 worker，
        # 落到库上才能保证同一段只被一个线程抽；at 用来清理崩溃留下的死行。
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS recall_claims("
            "chat_id TEXT NOT NULL, end_id INTEGER NOT NULL, at REAL NOT NULL,"
            " PRIMARY KEY(chat_id, end_id))")
        # chat_subs：这段会话「订阅」了哪几条自动化任务。
        # 跟规则上的 notifyChat 是两件事：notifyChat 是任务自己的归属会话（一个），
        # 订阅是别的会话主动说「这条任务有动静我也想看见」，可以多条。
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS chat_subs("
            "chat_id TEXT NOT NULL, rule TEXT NOT NULL, ts TEXT,"
            " PRIMARY KEY(chat_id, rule))")
        # chat_share：这段会话「分享出去只读看」的那条随机串。
        # 单独一张表而不是给 chats 加列：分享是可开关的动作，撤下来就该彻底没痕迹，
        # 删一行比擦一个字段干净；slug 建唯一索引，撞了也是数据库挡。
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS chat_share("
            "chat_id TEXT PRIMARY KEY, slug TEXT UNIQUE, at TEXT)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_share_slug ON chat_share(slug)")
        # chat_share_slice：只分享选中的那几条（「把这几句发给他看」）。
        # ids 存成逗号分隔的消息 id：读的时候按 id 取，删掉的那条自然就不在了，
        # 不需要在别处同步维护。
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS chat_share_slice("
            "slug TEXT PRIMARY KEY, chat_id TEXT NOT NULL, ids TEXT, at TEXT)")

    # ---------- 会话 ----------
    def create(self, title: str = "", agent: str = "", actor: str = "local",
               project: str = "", parent: str = "", goal_id: str = "") -> dict:
        cid = "c" + uuid.uuid4().hex[:12]
        ts = _now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO chats (id,title,agent,project,actor,created,updated,parent,goal_id) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (cid, title or "新会话", agent or "", str(project or ""),
                 actor or "", ts, ts, str(parent or ""), str(goal_id or "")))
            self._conn.commit()
        return {"id": cid, "title": title or "新会话", "agent": agent or "",
                "project": str(project or ""), "actor": actor or "",
                "created": ts, "updated": ts, "count": 0,
                "parent": str(parent or ""), "goal_id": str(goal_id or "")}

    def exists(self, cid: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM chats WHERE id=?", (str(cid or ""),)).fetchone()
        return bool(row)

    def list(self, actor: str = "", limit: int = 50, q: str = "",
             project=None, archived=None, actors=None) -> list[dict]:
        """列会话：默认最近 N 段，可按关键词、项目、归档状态筛。

        archived：None＝两边都要（搜索时就是这么用），False＝只要活跃的，True＝只要归档的。
        q 会在标题和消息正文里找。命中正文的会话从标题上看不出来，所以带一个 hit
        告诉页面「这条是因为正文里有这句话才被搜出来的」，否则人会以为搜错了。

        actors：一次认多个归属名。人的署名会变（默认 local → IP 昵称 → 换令牌），
        严格等值过滤会让「昨天还是我的」会话第二天从列表里消失——数据还在库里，
        只是被自己筛掉了。传一组名字就不会出现这种事。
        """
        where: list[str] = []
        args: list = []
        names = [str(x) for x in (actors or []) if str(x or "").strip()]
        if names:
            where.append("c.actor IN (" + ",".join("?" * len(names)) + ")")
            args.extend(names)
        elif actor:
            where.append("c.actor=?")
            args.append(actor)
        if archived is True:
            where.append("COALESCE(c.archived_at,'')<>''")
        elif archived is False:
            where.append("COALESCE(c.archived_at,'')=''")
        if project is not None:
            where.append("COALESCE(c.project,'')=?")
            args.append(str(project or ""))
        kw = " ".join(str(q or "").split())
        like = ""
        if kw:
            # LIKE 里的 % 和 _ 是通配符：人搜「50%」时不转义会把整库都搜出来
            like = "%" + (kw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")) + "%"
            where.append(
                "(c.title LIKE ? ESCAPE '\\' OR EXISTS (SELECT 1 FROM messages m "
                "WHERE m.chat_id=c.id AND m.content LIKE ? ESCAPE '\\'))")
            args.extend([like, like])
        sel = "SELECT c.*, (SELECT COUNT(*) FROM messages m WHERE m.chat_id=c.id) AS count"
        if like:
            sel += ", CASE WHEN c.title LIKE ? ESCAPE '\\' THEN 'title' ELSE 'content' END AS hit"
        sql = sel + " FROM chats c"
        if where:
            sql += " WHERE " + " AND ".join(where)
        # 时间戳只到秒：同一秒里建的两段会话靠 rowid 兜底，不然顺序随缘
        sql += " ORDER BY c.updated DESC, c.rowid DESC LIMIT ?"
        params = ([like] if like else []) + args + [int(limit)]
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    def counts(self, actor: str = "", actors=None) -> dict:
        """活跃 / 已归档各多少段：侧栏那个「已归档 · N」和空列表提示都要用。"""
        names = [str(x) for x in (actors or []) if str(x or "").strip()]
        if names:
            where = " WHERE actor IN (" + ",".join("?" * len(names)) + ")"
            args: tuple = tuple(names)
        else:
            where = " WHERE actor=?" if actor else ""
            args = (actor,) if actor else ()
        with self._lock:
            rows = self._conn.execute(
                "SELECT CASE WHEN COALESCE(archived_at,'')='' THEN 'active' ELSE 'archived' END AS k,"
                " COUNT(*) AS n FROM chats" + where + " GROUP BY k", args).fetchall()
        out = {"active": 0, "archived": 0}
        for r in rows:
            out[str(r["k"])] = int(r["n"] or 0)
        return out

    def set_archived(self, cid: str, on: bool = True) -> bool:
        """归档 / 移回列表。只改这一个字段，消息一条不删，updated 也不动。

        不动 updated 是有意的：按活跃时间排序是列表的语义，归档不是「有新动静」。
        """
        ts = _now() if on else ""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE chats SET archived_at=? WHERE id=?", (ts, str(cid or "")))
            self._conn.commit()
        return bool(cur.rowcount)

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

    def set_project(self, cid: str, project: str) -> bool:
        """把这段会话绑到一个工厂项目上（空＝解绑，回到默认工作区）。

        只改显示与干活目录，不动 messages：换目录不该重开会话。
        但 Agent 的原生会话是按目录存的（OpenCode 尤其），换目录再续那个 session
        等于在别的项目上下文里干活，所以这里顺手把原生会话丢掉。
        """
        with self._lock:
            cur = self._conn.execute(
                "UPDATE chats SET project=?, agent_session='', session_agent='', updated=? "
                "WHERE id=?",
                (str(project or ""), _now(), str(cid or "")))
            self._conn.commit()
        return bool(cur.rowcount)

    def set_goal(self, cid: str, goal_id: str) -> bool:
        """把目标钉到这段会话顶部（空＝取消）。

        跟 set_project 的本质区别：换项目会丢原生 session（目录变了，续着没意义），
        换目标只是换个「我们在围着哪件事聊」的抬头，不该动 session，也不动消息。
        """
        with self._lock:
            cur = self._conn.execute(
                "UPDATE chats SET goal_id=?, updated=? WHERE id=?",
                (str(goal_id or ""), _now(), str(cid or "")))
            self._conn.commit()
        return bool(cur.rowcount)

    def subs(self, cid: str) -> list[str]:
        """这段会话订阅了哪几条自动化任务。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT rule FROM chat_subs WHERE chat_id=? ORDER BY rowid",
                (str(cid or ""),)).fetchall()
        return [str(r["rule"]) for r in rows]

    def set_subs(self, cid: str, rules) -> list[str]:
        """整组覆盖这段会话的订阅（前端给的是最终想要的列表，不是增量）。"""
        cid = str(cid or "")
        want = []
        for r in (rules or []):
            name = str(r or "").strip()
            if name and name not in want:
                want.append(name[:80])
        ts = _now()
        with self._lock:
            self._conn.execute("DELETE FROM chat_subs WHERE chat_id=?", (cid,))
            for name in want:
                self._conn.execute(
                    "INSERT OR REPLACE INTO chat_subs (chat_id, rule, ts) VALUES (?,?,?)",
                    (cid, name, ts))
            self._conn.commit()
        return want

    def subscribers(self, rule: str) -> list[str]:
        """哪些会话订阅了这条规则。排序只保证稳定，不表达优先级。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT chat_id FROM chat_subs WHERE rule=? ORDER BY rowid",
                (str(rule or ""),)).fetchall()
        return [str(r["chat_id"]) for r in rows]

    def session(self, cid: str) -> dict:
        """这段会话续着的 Agent 原生会话：{id, agent}。没有就返回空串。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT agent_session, session_agent FROM chats WHERE id=?",
                (str(cid or ""),)).fetchone()
        if not row:
            return {"id": "", "agent": ""}
        return {"id": str(row["agent_session"] or ""),
                "agent": str(row["session_agent"] or "")}

    def set_session(self, cid: str, session: str, agent: str = "") -> bool:
        """记下（或清空）这段会话续着的 Agent 原生会话。"""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE chats SET agent_session=?, session_agent=? WHERE id=?",
                (str(session or ""), str(agent or ""), str(cid or "")))
            self._conn.commit()
        return bool(cur.rowcount)

    def seg_end_id(self, cid: str) -> int:
        """这段会话沉淀到哪条消息了。老库没有这列时返回 0（＝全都没沉淀过）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT seg_end_id FROM chats WHERE id=?", (str(cid or ""),)).fetchone()
        return int((row["seg_end_id"] if row else 0) or 0)

    def mark_seg_end(self, cid: str, mid: int) -> None:
        """把水位推到这条消息：之后再来新的才算「下一段」。"""
        with self._lock:
            self._conn.execute("UPDATE chats SET seg_end_id=? WHERE id=?",
                               (int(mid or 0), str(cid or "")))
            self._conn.commit()

    def set_recall_info(self, cid: str, info: dict) -> None:
        """记下这次沉淀的结果，给抽屉里那行「上次沉淀」用。"""
        import json as _j
        with self._lock:
            self._conn.execute("UPDATE chats SET recall_info=? WHERE id=?",
                               (_j.dumps(info or {}, ensure_ascii=False)[:2000], str(cid or "")))
            self._conn.commit()

    def recall_info(self, cid: str) -> dict:
        with self._lock:
            row = self._conn.execute("SELECT recall_info FROM chats WHERE id=?",
                                     (str(cid or ""),)).fetchone()
        raw = (row["recall_info"] if row else "") or ""
        if not raw:
            return {}
        import json as _j
        try:
            got = _j.loads(raw)
        except Exception:  # noqa: BLE001
            return {}
        return got if isinstance(got, dict) else {}

    def claim_recall(self, cid: str, end_id: int, ttl: float = 1800.0) -> bool:
        """抢「这段会话我来抽」的锁。抢到返回 True，别人正在抽返回 False。

        ttl 是为了兜底：进程被 kill 掉时行不会自己消失，超过 ttl 的行视为死锁清掉。
        """
        import time as _t
        cid, end_id = str(cid or ""), int(end_id or 0)
        with self._lock:
            self._conn.execute("DELETE FROM recall_claims WHERE at < ?",
                               (_t.time() - float(ttl),))
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO recall_claims(chat_id,end_id,at) VALUES(?,?,?)",
                (cid, end_id, _t.time()))
            self._conn.commit()
            return cur.rowcount > 0

    def release_recall(self, cid: str, end_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM recall_claims WHERE chat_id=? AND end_id=?",
                               (str(cid or ""), int(end_id or 0)))
            self._conn.commit()

    def delete(self, cid: str) -> bool:
        with self._lock:
            self._conn.execute("DELETE FROM messages WHERE chat_id=?", (str(cid or ""),))
            self._conn.execute("DELETE FROM chat_subs WHERE chat_id=?", (str(cid or ""),))
            # 会话删了，分享链接也必须一起失效，否则分享页还能翻到内容
            self._conn.execute("DELETE FROM chat_share WHERE chat_id=?", (str(cid or ""),))
            self._conn.execute("DELETE FROM chat_share_slice WHERE chat_id=?", (str(cid or ""),))
            cur = self._conn.execute("DELETE FROM chats WHERE id=?", (str(cid or ""),))
            self._conn.commit()
        return bool(cur.rowcount)

    # ---------- 只读分享 ----------
    def share(self, cid: str) -> dict:
        """这段会话现在有没有分享链接。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT slug, at FROM chat_share WHERE chat_id=?", (str(cid or ""),)).fetchone()
        if not row:
            return {"on": False, "slug": "", "at": ""}
        return {"on": True, "slug": str(row["slug"] or ""), "at": str(row["at"] or "")}

    def share_on(self, cid: str, slug: str) -> dict:
        """开通分享。已经开过就原样返回——同一个问题点两次不该换链接。"""
        old = self.share(cid)
        if old["on"]:
            return old
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO chat_share (chat_id, slug, at) VALUES (?,?,?)",
                (str(cid or ""), str(slug or ""), _now()))
            self._conn.commit()
        return self.share(cid)

    def share_off(self, cid: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM chat_share WHERE chat_id=?",
                                     (str(cid or ""),))
            self._conn.commit()
        return bool(cur.rowcount)

    def by_slug(self, slug: str) -> str:
        """按分享串反查会话 id；查不到/已撤下都是空串。"""
        if not str(slug or ""):
            return ""
        with self._lock:
            row = self._conn.execute("SELECT chat_id FROM chat_share WHERE slug=?",
                                     (str(slug or ""),)).fetchone()
        return str(row["chat_id"] or "") if row else ""

    def shared_map(self) -> dict:
        """{会话 id: slug}：整表读一遍就够，列表一屏最多几十条。"""
        with self._lock:
            rows = self._conn.execute("SELECT chat_id, slug FROM chat_share").fetchall()
        return {str(r["chat_id"]): str(r["slug"] or "") for r in rows}

    # ---------- 只读分享：选中的那几条 ----------
    def share_slice(self, cid: str, ids, slug: str) -> dict:
        """把「选中的这几句」单独做成一条只读链接。

        跟整段会话分享分开存：整段是长期开着的那一条（一个会话一条），摘录是
        一次性的（每次都新建，谁发的谁自己撤）。ids 按传入顺序去重后落库。
        """
        keep: list[int] = []
        for raw in (ids or []):
            try:
                n = int(raw)
            except (TypeError, ValueError):
                continue
            if n > 0 and n not in keep:
                keep.append(n)
        if not keep:
            return {"slug": "", "ids": [], "count": 0}
        ts = _now()
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO chat_share_slice (slug, chat_id, ids, at) "
                "VALUES (?,?,?,?)",
                (str(slug or ""), str(cid or ""),
                 ",".join(str(n) for n in keep), ts))
            self._conn.commit()
        return {"slug": str(slug or ""), "ids": keep, "count": len(keep), "at": ts}

    def slice_by_slug(self, slug: str) -> dict:
        """按摘录链接反查：{chat_id, ids}。查不到就是空的。"""
        if not str(slug or ""):
            return {"chat_id": "", "ids": []}
        with self._lock:
            row = self._conn.execute(
                "SELECT chat_id, ids FROM chat_share_slice WHERE slug=?",
                (str(slug or ""),)).fetchone()
        if not row:
            return {"chat_id": "", "ids": []}
        ids = []
        for bit in str(row["ids"] or "").split(","):
            try:
                n = int(bit)
            except (TypeError, ValueError):
                continue
            if n > 0:
                ids.append(n)
        return {"chat_id": str(row["chat_id"] or ""), "ids": ids}

    def drop_slices(self, cid: str) -> int:
        """会话没了，它的摘录链接也必须一起失效。"""
        with self._lock:
            cur = self._conn.execute("DELETE FROM chat_share_slice WHERE chat_id=?",
                                     (str(cid or ""),))
            self._conn.commit()
        return int(cur.rowcount or 0)

    # ---------- 消息 ----------
    def append(self, cid: str, role: str, content: str, meta: str = "",
               dur: float | None = None, by: str = "") -> dict:
        ts = _now()
        sec = round(float(dur), 2) if dur is not None else None
        writer = str(by or "")
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO messages (chat_id,role,content,meta,ts,dur,by) "
                "VALUES (?,?,?,?,?,?,?)",
                (str(cid or ""), str(role or ""), str(content or ""), str(meta or ""),
                 ts, sec, writer))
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
        return {"id": mid, "role": role, "content": content, "meta": meta,
                "ts": ts, "dur": sec, "by": writer}

    def messages(self, cid: str, limit: int = 0, after: int = 0) -> list[dict]:
        cols = "id,role,content,meta,ts,dur,by,pin"
        where = "FROM messages WHERE chat_id=?"
        args: list = [str(cid or "")]
        if after:
            # 增量取：多人同会话时页面靠它补齐别人说的话，不用每次拉全量
            where += " AND id > ?"
            args.append(int(after))
        if limit:
            # 取最近 N 条（先按 id 倒序截断，再翻回正序给前端）
            sql = ("SELECT %s FROM (SELECT %s %s ORDER BY id DESC LIMIT ?) ORDER BY id"
                   % (cols, cols, where))
            args.append(int(limit))
        else:
            sql = "SELECT %s %s ORDER BY id" % (cols, where)
        with self._lock:
            rows = self._conn.execute(sql, tuple(args)).fetchall()
        return [dict(r) for r in rows]

    def match_message(self, cid: str, q: str) -> dict | None:
        """这段会话里最近一条提到 q 的消息：搜索结果要指着那句，不能只说"这段里有"。

        倒序取一条就够——人找的是"在哪儿说过这事"，最近那次通常就是他要回看的那次。
        """
        word = str(q or "").strip()
        if not word:
            return None
        like = "%" + "".join(LIKE_ESC.get(ch, ch) for ch in word) + "%"
        with self._lock:
            row = self._conn.execute(
                "SELECT id,role,content,by,ts FROM messages "
                "WHERE chat_id=? AND content LIKE ? ESCAPE '\\' ORDER BY id DESC LIMIT 1",
                (str(cid or ""), like)).fetchone()
        return dict(row) if row else None

    def last_id(self, cid: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(id) AS m FROM messages WHERE chat_id=?", (str(cid or ""),)).fetchone()
        return int((row["m"] if row else 0) or 0)

    def message(self, cid: str, mid: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id,role,content,meta,ts,dur,by,pin FROM messages WHERE chat_id=? AND id=?",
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
            # 消息被截断了，Agent 那边的原生会话还记着被删掉的那几轮：
            # 继续续它，模型会接着一段页面上并不存在的对话说话。丢掉重开。
            self._conn.execute(
                "UPDATE chats SET agent_session='', session_agent='', updated=? WHERE id=?",
                (_now(), str(cid or "")))
            self._conn.commit()
        return int(cur.rowcount or 0)

    def set_pin(self, cid: str, mid: int, on: bool = True) -> dict | None:
        """把一句钉住 / 取消钉住。钉住的话每轮都会原样带进提示词，不被历史压缩吃掉。"""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE messages SET pin=? WHERE chat_id=? AND id=?",
                (1 if on else 0, str(cid or ""), int(mid)))
            self._conn.commit()
        return self.message(cid, mid) if cur.rowcount else None

    def pinned(self, cid: str) -> list[dict]:
        """这段会话里被钉住的话：按原顺序，谁说的、说的什么。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id,role,content,by,ts,pin FROM messages "
                "WHERE chat_id=? AND COALESCE(pin,0)<>0 ORDER BY id",
                (str(cid or ""),)).fetchall()
        return [dict(r) for r in rows]

    def history(self, cid: str, turns: int = HISTORY_TURNS,
                skip_ids: set | None = None) -> list[dict]:
        """最近几轮，喂回提示词用。只取一问一答，动作细节不带（那是给页面看的）。"""
        if not cid:
            return []
        # 钉住的那几句单独装一段给 Agent，这里排掉，免得同一句话在提示词里出现两遍
        skip = {int(x) for x in (skip_ids or set())}
        rows = [r for r in self.messages(cid, limit=max(2, int(turns) * 2))
                if r["role"] in ("user", "bot") and str(r["content"] or "").strip()
                and int(r.get("id") or 0) not in skip]
        # 一段会话里有两个以上的人在说话时，「谁说的」本身就是上下文：不标发言人，
        # Agent 会把张三的判断当成李四的意思接着往下答。一个人自己聊不标，
        # 免得每句前面都挂一遍自己的名字。
        speakers = {str(r.get("by") or "") for r in rows if r["role"] == "user"}
        speakers.discard("")
        tagged = len(speakers) > 1
        out = []
        for r in rows:
            text = str(r["content"] or "")
            by = str(r.get("by") or "")
            if tagged and r["role"] == "user" and by:
                text = f"{by}：{text}"
            out.append({"role": r["role"], "content": text})
        return out

    def dumps_meta(self, meta) -> str:
        """meta 允许传 dict / list，统一存成 JSON 串；空就存空串。"""
        if not meta:
            return ""
        if isinstance(meta, str):
            return meta
        return json.dumps(meta, ensure_ascii=False)
