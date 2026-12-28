"""审计日志：谁、从哪个 IP、动了什么。

为什么单独一个 sqlite：审计要能查、要能留、要能在服务重启后还在。放在
facts 或 JSONL 都不合适——facts 会被重放拖慢，JSONL 查起来要全表扫。

记四类事，刻意分开：
- 访问（visit）：GET 打开页面。用来回答「谁从哪个 IP 来过」。
- 变更（change）：POST/PUT/PATCH/DELETE。增删改都在这里，回答「谁干的」。
- 拒绝（denied）：被 Guard 挡下的 401/403。搞破坏的人最先在这里露头。
- 调 Agent（agent）：真的把活交给 Agent 的那一次调用。别人问你「它当时看到的是
  什么、回了什么」，只有这一条能回答，光有 HTTP 那条不够——调 Agent 是异步的，
  HTTP 200 只说明请求收下了。

三条自律：
1. HTTP 那三类别记请求体。里面可能有口令、令牌，审计日志不该成为新的泄露源。
2. 只记「人话动作 + 目标路径」，不记 cookie、不记 header 全文。UA 截断留着。
3. 调 Agent 这一条是唯一破例：提示词与回复各留前 CLIP 字（明确标了截断与原文长度），
   因为「它为什么这么答」只能从提示词里追。凭据不随提示词下发（连接器凭据是环境
   变量），所以这里不会带入口令。
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit (
  id     INTEGER PRIMARY KEY AUTOINCREMENT,
  ts     TEXT NOT NULL,
  ip     TEXT,
  actor  TEXT,
  role   TEXT,
  method TEXT,
  path   TEXT,
  action TEXT,
  target TEXT,
  status INTEGER,
  ms     INTEGER,
  ua     TEXT,
  kind   TEXT,
  extra  TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(id DESC);
CREATE INDEX IF NOT EXISTS idx_audit_ip ON audit(ip);
CREATE INDEX IF NOT EXISTS idx_audit_kind ON audit(kind);
"""

# 只留最近这么多条：审计是查问题的，不是无限归档。超了从最老的开始丢。
MAX_ROWS = 50000
PRUNE_EVERY = 500            # 每写这么多条顺手清一次，别每条都数行数

# path 里的资源名 → 人话
_NOUN = [
    ("connector-plugins", "连接器插件"),
    ("connectors", "连接器"),
    ("todo-sources", "待办源"),
    ("todos", "待办"),
    ("rules", "自动化规则"),
    ("projects", "项目"),
    ("tickets", "工单"),
    ("tokens", "访问令牌"),
    ("chats", "会话"),
    ("chat-mentions", "引用对象"),
    ("agents", "Agent"),
    ("filewatch", "文件监控"),
    ("watch", "拍板订阅"),
    ("issues", "issue"),
    ("goals", "目标"),
    ("share", "分享"),
    ("attachments", "附件"),
    ("backups", "备份"),
    ("ingress", "外部事件入口"),
    ("config", "系统参数"),
    ("assistant", "一次问话"),
    ("trash", "回收站"),
]

# 结尾那段动词 → 人话（比 "修改 /api/xxx/run" 有用得多）
_VERB = {
    "run": "发起执行", "run/stop": "停止执行", "stop": "停止",
    "cancel": "撤销", "hold": "挂起", "rewind": "回退一步",
    "merge": "合并", "sync": "同步", "sync-base": "同步基线",
    "import": "导入", "export": "导出", "restore": "恢复",
    "test": "试连", "doctor": "自检", "refresh": "刷新缓存",
    "reload": "重载", "revoke": "作废", "renew": "续期",
    "link": "生成邀请链接", "enable": "启用", "disable": "停用",
    "enabled": "启用/停用", "pin": "置顶/取消置顶", "copy": "复制",
    "draft": "存草稿", "truncate": "截断会话", "review": "复核",
    "stage": "推进阶段", "notes": "记备注", "attempts": "重试",
    "makeup": "补跑", "try": "试跑", "rerun": "重跑检查",
    "preview": "预览", "apply": "应用", "adopt": "采纳",
    "optimize": "优化提示词", "resolve": "解析引用",
    "detail": "查看引用详情", "messages": "改消息", "share": "改分享",
    "lan": "开关内网访问", "answer": "回复拍板", "stream": "发问",
    "chat": "发问", "login": "登录", "logout": "退出登录",
    "delete": "删除", "upload": "上传", "clear": "清空",
    "preview": "预览", "test": "自检",
}

_default_verb = {"POST": "新建", "PUT": "修改", "PATCH": "修改", "DELETE": "删除"}

# 一些固定的整体动作（比起拼名词更准确）
_FIXED = [
    (r"^/login$", "POST", "登录"),
    (r"^/logout$", "POST", "退出登录"),
    (r"^/factory/api/assistant/stream$", "POST", "在会话里发问"),
    (r"^/factory/api/assistant$", "POST", "一句话操作"),
    (r"^/factory/api/assistant/stop$", "POST", "终止这一轮回答"),
    (r"^/factory/api/share/lan$", "POST", "开关内网访问"),
    (r"^/api/share/lan$", "POST", "开关内网访问"),
    (r"^/api/config$", "POST", "改系统参数"),
    (r"^/api/admin/restore$", "POST", "从备份恢复"),
    (r"^/api/admin/notify/test$", "POST", "试发通知"),
]

_RE_ID = re.compile(r"^[0-9a-f]{6,}$|^\d+$", re.I)


def describe(method: str, path: str) -> tuple[str, str]:
    """把一个请求翻成「动作 + 对象」，给审计页直接看。"""
    p = str(path or "")
    m = str(method or "GET").upper()
    if m in ("GET", "HEAD"):
        return "打开页面", p
    for pat, mm, text in _FIXED:
        if mm == m and re.match(pat, p):
            return text, p
    segs = [s for s in p.strip("/").split("/") if s]
    tail = segs[-1] if segs else ""
    verb = _VERB.get(tail)
    noun, noun_i = "", -1
    for i, s in enumerate(segs):
        for key, label in _NOUN:
            if s == key:
                noun, noun_i = label, i
                break
        if noun:
            break
    if verb and noun:
        # 动词挂在名词上：顺手带上动的是哪一个（规则名 / 工单号 / 令牌 id）
        who = ""
        if 0 <= noun_i < len(segs) - 2:
            who = segs[noun_i + 1]
        return (verb + "·" + noun), ((noun + " " + who).strip() or p)
    if verb:
        return verb, p
    if noun:
        return (_default_verb.get(m, "改了") + noun), p
    return _default_verb.get(m, "改了"), p


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


# ---------------- 全局一份 + 「这次调用属于谁」的线程上下文 ----------------
# 审计要能在 agent.py（离 web 很远）里写一条，所以放一个模块级引用，由 webapp 启动时
# bind() 进来；没 bind 就当没开审计，安静跳过，不能让业务因为审计没接上而报错。
CLIP = 1500                  # 提示词/回复各留多少字：够看清它为什么这么答，又不至于把库撑爆
_LOG: "AuditLog | None" = None
_CTX = threading.local()


def bind(log: "AuditLog | None") -> None:
    global _LOG
    _LOG = log


def log() -> "AuditLog | None":
    return _LOG


def tag(**kw) -> None:
    """给当前线程的 Agent 调用打标签：哪个会话、谁、从哪个 IP 来的。

    用线程局部而不是往函数里加参数：_agent 下面还隔着几层，一路传参会漏。
    """
    cur = dict(getattr(_CTX, "tags", {}) or {})
    for k, v in kw.items():
        if v in (None, ""):
            cur.pop(k, None)
        else:
            cur[k] = v
    _CTX.tags = cur


def tags_now() -> dict:
    return dict(getattr(_CTX, "tags", {}) or {})


def clear_tags() -> None:
    _CTX.tags = {}


def _clip(text: object, n: int = CLIP) -> tuple[str, int]:
    raw = str(text or "")
    return raw[:n], len(raw)


def record_agent(*, agent: str = "", job: str = "", ok: bool = True, ms: int = 0,
                 prompt: str = "", reply: str = "", error: str = "", session: str = "",
                 cwd: str = "", note: str = "") -> None:
    """给 agent 层用的薄入口：没有审计实例就什么都不做。"""
    lg = _LOG
    if lg is None:
        return
    try:
        lg.agent_call(agent=agent, job=job, ok=ok, ms=ms, prompt=prompt,
                      reply=reply, error=error, session=session, cwd=cwd, note=note)
    except Exception:      # 审计失败不能影响 Agent 调用
        pass


class AuditLog:
    """一条 sqlite 连接，写串行；查询走只读语句，不阻塞写入。"""

    def __init__(self, db_path: Path | str):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._writes = 0
        self._conn = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.executescript(SCHEMA)
        self._migrate()
        self._conn.commit()

    def _migrate(self) -> None:
        """老库里没有 extra 列：补上，老记录这一列是空。"""
        try:
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(audit)")}
            if "extra" not in cols:
                self._conn.execute("ALTER TABLE audit ADD COLUMN extra TEXT")
        except Exception:
            pass

    def record(self, *, ip: str = "", actor: str = "", role: str = "",
               method: str = "", path: str = "", action: str = "",
               target: str = "", status: int = 0, ms: int = 0,
               ua: str = "", kind: str = "change", extra: str = "") -> None:
        try:
            with self._lock:
                self._conn.execute(
                    "INSERT INTO audit (ts,ip,actor,role,method,path,action,target,"
                    "status,ms,ua,kind,extra) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (_now(), str(ip)[:64], str(actor)[:60], str(role)[:20],
                     str(method)[:8], str(path)[:400], str(action)[:40],
                     str(target)[:400], int(status or 0), int(ms or 0),
                     str(ua)[:200], str(kind)[:10], str(extra or "")[:12000]))
                self._conn.commit()
                self._writes += 1
                if self._writes % PRUNE_EVERY == 0:
                    self._prune()
        except Exception:      # 审计失败不能影响业务请求
            pass

    def agent_call(self, *, agent: str = "", job: str = "", ok: bool = True,
                   ms: int = 0, prompt: str = "", reply: str = "",
                   error: str = "", session: str = "", cwd: str = "",
                   note: str = "") -> None:
        """一条「调 Agent」记录：谁在哪个会话里、让它干什么、它回了什么。

        为什么单独一类而不是塞进 change：调 Agent 是异步的，HTTP 那条只说明
        请求收下了（200），真正的结果要等 Agent 跑完——只有这条能回答「它当时
        看到什么、答了什么、跑了多久、有没有报错」。提示词与回复各留前 CLIP 字，
        同时记原文长度，看的人自己判断是不是被截断了。
        """
        tags = tags_now()
        p_txt, p_len = _clip(prompt, CLIP)
        r_txt, r_len = _clip(reply, CLIP)
        detail = {
            "agent": str(agent or ""),
            "job": str(job or ""),
            "ok": bool(ok),
            "promptChars": p_len, "replyChars": r_len,
            "prompt": p_txt, "reply": r_txt,
            "promptTruncated": p_len > len(p_txt),
            "replyTruncated": r_len > len(r_txt),
            "error": str(error or "")[:600],
            "session": str(session or "")[:80],
            "cwd": str(cwd or "")[:300],
            "note": str(note or "")[:120],
        }
        for k in ("cid", "actor", "ip", "via", "ticket", "project", "turn"):
            if tags.get(k):
                detail[k] = str(tags[k])[:120]
        try:
            extra = json.dumps(detail, ensure_ascii=False)
        except Exception:
            extra = ""
        self.record(ip=str(tags.get("ip") or ""), actor=str(tags.get("actor") or ""),
                    method="AGENT", path=("/agent/" + str(job or "manual"))[:400],
                    action="调 Agent", target=(str(agent or "agent") +
                                              (" · " + str(tags["cid"]) if tags.get("cid") else "")
                                              + ((" · " + str(job)) if job else ""))[:400],
                    status=200 if ok else 500, ms=int(ms or 0),
                    kind="agent", extra=extra)

    def _prune(self) -> None:
        try:
            row = self._conn.execute("SELECT MAX(id) AS m FROM audit").fetchone()
            top = int((row["m"] if row else 0) or 0)
            if top > MAX_ROWS:
                self._conn.execute("DELETE FROM audit WHERE id <= ?", (top - MAX_ROWS,))
                self._conn.commit()
        except Exception:
            pass

    def query(self, limit: int = 200, ip: str = "", q: str = "",
              kind: str = "", actor: str = "") -> list[dict]:
        sql = ("SELECT id,ts,ip,actor,role,method,path,action,target,status,ms,ua,kind,extra "
               "FROM audit")
        where, args = [], []
        if ip:
            where.append("ip = ?")
            args.append(str(ip))
        if kind:
            where.append("kind = ?")
            args.append(str(kind))
        if actor:
            where.append("actor = ?")
            args.append(str(actor))
        if q:
            # extra 也搜：想看「哪一轮问过这个」时，提示词正文比路径有用得多
            where.append("(path LIKE ? OR action LIKE ? OR target LIKE ? OR actor LIKE ?"
                         " OR extra LIKE ?)")
            like = "%" + str(q) + "%"
            args.extend([like, like, like, like, like])
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(max(1, min(int(limit or 200), 2000)))
        with self._lock:
            rows = self._conn.execute(sql, tuple(args)).fetchall()
        return [dict(r) for r in rows]

    def today(self) -> dict:
        """概览：今天多少条、几个 IP、几次变更、几次被拒、调了几次 Agent。"""
        day = time.strftime("%Y-%m-%d")
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n, COUNT(DISTINCT ip) AS ips, "
                "SUM(kind='change') AS changes, SUM(kind='denied') AS denied, "
                "SUM(kind='agent') AS agents "
                "FROM audit WHERE ts >= ?", (day,)).fetchone()
        if not row:
            return {"n": 0, "ips": 0, "changes": 0, "denied": 0, "agents": 0}
        return {"n": int(row["n"] or 0), "ips": int(row["ips"] or 0),
                "changes": int(row["changes"] or 0), "denied": int(row["denied"] or 0),
                "agents": int(row["agents"] or 0)}

    def ips(self, limit: int = 50) -> list[dict]:
        """最近出现过的 IP：谁是这台机器上的常客。

        按 MAX(id) 排而不是按时间：ts 只到秒，同一秒里几个 IP 谁后到排不出来。
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT ip, MAX(ts) AS last, COUNT(*) AS n FROM audit "
                "GROUP BY ip ORDER BY MAX(id) DESC LIMIT ?", (int(limit),)).fetchall()
        return [dict(r) for r in rows]
