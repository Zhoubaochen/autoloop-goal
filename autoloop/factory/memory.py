"""长期记忆：这台机器记住的事，跨会话、跨 Agent 都在。

跟「会话」的分工：
- 会话（chat.sqlite3 + Agent 原生 session）记的是这段对话里说过什么，换一段就没了；
- 这里记的是「值得一直记住的事实」——用户是谁、项目怎么跑、某个坑别再踩。
  每轮都注入现场，所以换 Agent、换会话、重启都还在。

分三级，范围不同：
- me：只给这个人的（owner = actor，靠 IP 昵称认，换机器就换人）
- project：跟着项目走（owner = 项目 id），删项目时一起清
- team：所有人都看得到（owner 空）

存哪儿：<home>/memory.sqlite3。手改不推荐；要看/要改走 /factory/api/memory，
导出成 Markdown 也走那里。每条改动都留一行历史，写错了能看出来原值是什么。
"""

from __future__ import annotations

import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path

SCOPES = ("me", "project", "team")
KEY_MAX = 60
VALUE_MAX = 600
SEARCH_LIMIT = 20

# 挂 md 当记忆：单个文件最多读多少字、全部文件合计多少字。
# 给太大会把提示词撑爆（一个 README 就上万字），太少又读不出规矩，取中间。
FILE_CHARS = 4000
FILES_CHARS = 12000
# 只认这几种后缀：顺手挂个 .exe、.png 进提示词只会是乱码。
FILE_EXTS = (".md", ".markdown", ".txt")

SCHEMA = """
CREATE TABLE IF NOT EXISTS memory (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL DEFAULT '',
    mkey TEXT NOT NULL,
    mvalue TEXT NOT NULL,
    pinned INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    used REAL NOT NULL DEFAULT 0,
    uses INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_memory_scope_key ON memory(scope, owner, mkey);
CREATE INDEX IF NOT EXISTS ix_memory_used ON memory(used);
CREATE TABLE IF NOT EXISTS memory_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mid TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    mkey TEXT NOT NULL,
    old_value TEXT NOT NULL DEFAULT '',
    new_value TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    at REAL NOT NULL
);
-- settings：跟记忆配套的一点点配置。目前只有一个用途：挂哪些 md 当记忆。
-- 放这儿不占 config.json 的字段，也不用改 config.py（那边有人在改）。
CREATE TABLE IF NOT EXISTS settings (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL DEFAULT ''
);
"""

# 一个进程一把锁：写记忆是很小的操作，串起来比调 sqlite 的 busy timeout 稳。
_lock = threading.Lock()


class MemoryError_(Exception):
    """记忆读写出的错：带上给人看的一句话。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _db_path() -> Path:
    from autoloop.config import home_dir
    return home_dir() / "memory.sqlite3"


def _conn() -> sqlite3.Connection:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


def _clean_key(key: str) -> str:
    """键要能当标题念：去空白、去句末标点，超长截断。别的字符都留着（中文键很正常）。"""
    k = " ".join(str(key or "").split()).strip(" 。．.，,：:；;!！?？")
    if not k:
        raise MemoryError_("memory_key_empty", "没听出要记的是哪件事（缺 key）")
    return k[:KEY_MAX]


def _clean_value(value: str) -> str:
    v = " ".join(str(value or "").split()).strip()
    if not v:
        raise MemoryError_("memory_value_empty", "只给了名字没给内容，记不住")
    return v[:VALUE_MAX]


def _norm_scope(scope: str) -> str:
    s = str(scope or "").strip().lower()
    if s in ("", "me", "self", "personal", "我", "个人"):
        return "me"
    if s in ("project", "proj", "项目"):
        return "project"
    if s in ("team", "shared", "团队", "全局"):
        return "team"
    raise MemoryError_("memory_scope_bad", f"记的范围只能是 me / project / team，不认「{scope}」")


def _owner_for(scope: str, owner: str) -> str:
    o = str(owner or "").strip()
    if scope == "team":
        return ""
    if not o:
        raise MemoryError_(
            "memory_owner_missing",
            "这条要记在项目上，但不知道是哪个项目" if scope == "project"
            else "不知道你是谁，记不了个人记忆（先选个身份）")
    return o


def _row_out(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    return {"id": row["id"], "scope": row["scope"], "owner": row["owner"],
            "key": row["mkey"], "value": row["mvalue"],
            "pinned": bool(row["pinned"]), "created": row["created"],
            "updated": row["updated"], "used": row["used"], "uses": row["uses"]}


def _log(conn: sqlite3.Connection, mid: str, scope: str, owner: str, key: str,
         old: str, new: str, action: str, actor: str) -> None:
    conn.execute(
        "INSERT INTO memory_log(mid,scope,owner,mkey,old_value,new_value,action,actor,at)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (mid, scope, owner, key, old or "", new or "", action, actor or "", time.time()))


def put(scope: str, owner: str, key: str, value: str, actor: str = "",
        pinned: bool | None = None) -> dict:
    """记一条。同一个 key 再记就是覆盖，旧值留在历史里。

    pinned 是三态：None 保持原样（Agent 重记同一个事实时不该顺手把钉住的取消），
    True/False 是明确要求钉住或取消钉住（页面上的按钮走这条）。
    """
    sc = _norm_scope(scope)
    ow = _owner_for(sc, owner)
    k = _clean_key(key)
    v = _clean_value(value)
    now = time.time()
    with _lock:
        conn = _conn()
        try:
            row = conn.execute(
                "SELECT * FROM memory WHERE scope=? AND owner=? AND mkey=?",
                (sc, ow, k)).fetchone()
            if row:
                keep_pin = bool(row["pinned"]) if pinned is None else bool(pinned)
                conn.execute(
                    "UPDATE memory SET mvalue=?, updated=?, pinned=? WHERE id=?",
                    (v, now, 1 if keep_pin else 0, row["id"]))
                _log(conn, row["id"], sc, ow, k, row["mvalue"], v, "update", actor)
                mid = row["id"]
                created, used, uses = row["created"], row["used"], row["uses"]
            else:
                mid = "m_" + uuid.uuid4().hex[:12]
                created = used = now
                uses = 0
                conn.execute(
                    "INSERT INTO memory(id,scope,owner,mkey,mvalue,pinned,created,updated,used,uses)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (mid, sc, ow, k, v, 1 if pinned else 0, now, now, now, 0))
                _log(conn, mid, sc, ow, k, "", v, "add", actor)
            conn.commit()
        finally:
            conn.close()
    return {"id": mid, "scope": sc, "owner": ow, "key": k, "value": v,
            "created": created, "updated": now, "used": used, "uses": uses}


def get(scope: str, owner: str, key: str) -> dict | None:
    sc = _norm_scope(scope)
    ow = _owner_for(sc, owner)
    with _lock:
        conn = _conn()
        try:
            return _row_out(conn.execute(
                "SELECT * FROM memory WHERE scope=? AND owner=? AND mkey=?",
                (sc, ow, _clean_key(key))).fetchone())
        finally:
            conn.close()


def find(key: str, scope: str = "", actor: str = "", pid: str = "") -> dict | None:
    """按 key 找一条：给了范围就限定范围，没给就 me→project→team 依次找。

    「我这条」和「项目这条」的 owner 不是同一个东西（人 / 项目 id），所以这里收
    actor 和 pid 两个参数，各自用，别让调用方自己想该传哪个。
    """
    try:
        k = _clean_key(key)
    except MemoryError_:
        return None
    order = [_norm_scope(scope)] if scope else ["me", "project", "team"]
    for sc in order:
        if sc == "me":
            if not actor:
                continue
            owner = actor
        elif sc == "project":
            if not pid:
                continue
            owner = pid
        else:
            owner = ""
        with _lock:
            conn = _conn()
            try:
                row = conn.execute(
                    "SELECT * FROM memory WHERE scope=? AND owner=? AND mkey=?",
                    (sc, owner, k)).fetchone()
            finally:
                conn.close()
        if row:
            return _row_out(row)
    return None


def forget(key: str, scope: str = "", actor: str = "", pid: str = "") -> dict | None:
    """删一条。找不到就返回 None，让上层说清「本来就没记过」。"""
    row = find(key, scope, actor=actor, pid=pid)
    if not row:
        return None
    with _lock:
        conn = _conn()
        try:
            conn.execute("DELETE FROM memory WHERE id=?", (row["id"],))
            _log(conn, row["id"], row["scope"], row["owner"], row["key"],
                 row["value"], "", "forget", actor)
            conn.commit()
        finally:
            conn.close()
    return row


def listing(actor: str = "", pid: str = "", scope: str = "", limit: int = 200) -> list[dict]:
    """能看到的记忆：team + 这个人的 me + 这个项目的 project。"""
    rows: list[dict] = []
    with _lock:
        conn = _conn()
        try:
            if scope:
                scopes = [_norm_scope(scope)]
            else:
                scopes = ["team"]
                if actor:
                    scopes.append("me")
                if pid:
                    scopes.append("project")
            for sc in scopes:
                if sc == "team":
                    q, params = "SELECT * FROM memory WHERE scope='team'", ()
                elif sc == "me":
                    if not actor:
                        continue
                    q, params = "SELECT * FROM memory WHERE scope='me' AND owner=?", (actor,)
                else:
                    if not pid:
                        continue
                    q, params = "SELECT * FROM memory WHERE scope='project' AND owner=?", (pid,)
                for row in conn.execute(q + " ORDER BY pinned DESC, updated DESC LIMIT ?",
                                        params + (limit,)):
                    rows.append(_row_out(row))
        finally:
            conn.close()
    return rows


def search(text: str, actor: str = "", pid: str = "", limit: int = SEARCH_LIMIT) -> list[dict]:
    """按词找：key 或内容里含这段字就算。中文不分词，直接 LIKE；量小够用。"""
    q = " ".join(str(text or "").split()).strip()
    if not q:
        return []
    like = "%" + q + "%"
    scopes = ["team"]
    if actor:
        scopes.append("me")
    if pid:
        scopes.append("project")
    ph = ",".join("?" * len(scopes))
    out = []
    with _lock:
        conn = _conn()
        try:
            rows = conn.execute(
                f"SELECT * FROM memory WHERE scope IN ({ph}) AND (mkey LIKE ? OR mvalue LIKE ?)"
                " ORDER BY pinned DESC, updated DESC LIMIT ?",
                tuple(scopes) + (like, like, limit)).fetchall()
            for row in rows:
                d = _row_out(row)
                if d["scope"] == "me" and d["owner"] != actor:
                    continue
                out.append(d)
            return out
        finally:
            conn.close()


def touch(ids: list[str]) -> None:
    """注入过就算用过：下次预算不够时，最近用过的优先留。"""
    ids = [i for i in (ids or []) if i]
    if not ids:
        return
    now = time.time()
    with _lock:
        conn = _conn()
        try:
            conn.executemany("UPDATE memory SET used=?, uses=uses+1 WHERE id=?",
                             [(now, i) for i in ids])
            conn.commit()
        finally:
            conn.close()


def _fit_size(row: dict) -> int:
    return len(row["key"]) + len(row["value"]) + 6


# 多久没碰过就提示「可能变了」。端口、路径、分支这类东西会变，
# 记住一个三个月前的端口比不记更危险——模型会拿它当真。
STALE_DAYS = 60

# 做关键词切分时忽略的字：太短、太泛，切出来只会乱命中
_NOISE = {"这个", "那个", "什么", "怎么", "可以", "我们", "你们", "一下", "帮我",
          "现在", "然后", "还是", "是不", "不是", "有没", "没有", "的呢"}


def _tokens(query: str) -> list[str]:
    """把这句话切成几个能吃到的关键词：中文按 2–4 字滑窗，英文按词。"""
    text = str(query or "")
    if not text:
        return []
    words = [w for w in re.split(r"[^0-9A-Za-z_\u4e00-\u9fa5]+", text) if w]
    out: list[str] = []
    for w in words:
        if re.fullmatch(r"[0-9A-Za-z_]+", w):
            if len(w) >= 2:
                out.append(w.lower())
            continue
        if len(w) <= 4:
            out.append(w)
            continue
        # 长中文片段切 2 字窗口，「跑测试」这种能命中，「现在几点」这种会被 _NOISE 挡
        for i in range(len(w) - 1):
            piece = w[i:i + 2]
            if piece not in _NOISE:
                out.append(piece)
    seen: list[str] = []
    for t in out:
        if t not in seen:
            seen.append(t)
    return seen[:24]


def _hits(row: dict, tokens: list[str]) -> int:
    if not tokens:
        return 0
    hay = (str(row.get("key") or "") + " " + str(row.get("value") or "")).lower()
    return sum(1 for t in tokens if t in hay)


def _stale_days(row: dict) -> int:
    """这条多久没被碰过（天）。钉住的不算过期，那是人明确要留的。"""
    if row.get("pinned"):
        return 0
    last = max(float(row.get("used") or 0), float(row.get("updated") or 0))
    if not last:
        return 0
    return int((time.time() - last) / 86400)


def context_lines(actor: str = "", pid: str = "", budget: int = 700,
                  query: str = "") -> list[str]:
    """给提示词的记忆块：钉住的先上，然后跟这句话相关的优先，再按最近用过排序。

    为什么要看 query：以前只按时间排，问「这个项目怎么跑测试」时可能先把三条称呼塞进去。
    预算按字符算，不按条数——一条 300 字的项目规矩和一条 5 字的名字，不该同样占一格。
    """
    try:
        rows = listing(actor=actor, pid=pid)
    except Exception:  # noqa: BLE001 - 记忆读不出来不该让这句话整体失败
        return []
    if not rows:
        return []
    tokens = _tokens(query)
    rows.sort(key=lambda r: (0 if r["pinned"] else 1,
                             -_hits(r, tokens),
                             -(r["used"] or r["updated"] or 0)))
    used_chars = 0
    picked: list[dict] = []
    dropped = 0
    for r in rows:
        size = _fit_size(r)
        if picked and used_chars + size > budget:
            dropped += 1
            continue
        picked.append(r)
        used_chars += size
    if not picked:
        return []
    label = {"me": "关于你", "project": "这个项目", "team": "团队"}
    lines = ["【长期记忆】（跨会话记住的事，不是这一句里说的）"]
    for r in picked:
        pin = "（钉住）" if r["pinned"] else ""
        days = _stale_days(r)
        stale = f"（{days} 天前记的，可能变了，用之前先确认）" if days >= STALE_DAYS else ""
        lines.append(f"- [{label.get(r['scope'], r['scope'])}] {r['key']}：{r['value']}{pin}{stale}")
    if dropped:
        lines.append(f"（另有 {dropped} 条没列出来，问「你还记得什么」或在记忆页里看）")
    touch([r["id"] for r in picked])
    return lines


def clear_scope(scope: str, owner: str, actor: str = "") -> int:
    """整片清掉（删项目时用）：返回删了几条。"""
    sc = _norm_scope(scope)
    ow = _owner_for(sc, owner)
    with _lock:
        conn = _conn()
        try:
            rows = conn.execute("SELECT * FROM memory WHERE scope=? AND owner=?",
                                (sc, ow)).fetchall()
            for row in rows:
                conn.execute("DELETE FROM memory WHERE id=?", (row["id"],))
                _log(conn, row["id"], sc, ow, row["mkey"], row["mvalue"], "", "clear", actor)
            conn.commit()
            return len(rows)
        finally:
            conn.close()


def _when(ts: float) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    except Exception:  # noqa: BLE001
        return ""


def markdown(actor: str = "", pid: str = "") -> str:
    """导出成人看的样子：按范围分组，带时间和来源。"""
    rows = listing(actor=actor, pid=pid)
    head = ["# 记忆", "",
            "> 这台机器记着的事。分「关于你 / 这个项目 / 团队」三档，每轮对话都会带进上下文。",
            "> 手改数据库不推荐；要改走对话说「把 XX 改成 YY」，或者直接删掉重记。", ""]
    if not rows:
        head.append("（还没有记任何东西。说「记住：某某」就会记一条。）")
        return "\n".join(head) + "\n"
    groups = {"me": "关于你", "project": "这个项目", "team": "团队"}
    for sc in ("me", "project", "team"):
        part = [r for r in rows if r["scope"] == sc]
        if not part:
            continue
        head.append(f"## {groups[sc]}（{len(part)}）")
        head.append("")
        for r in part:
            pin = " 📌" if r["pinned"] else ""
            head.append(f"- **{r['key']}**{pin}：{r['value']}  ")
            head.append(f"  <sub>{_when(r['updated'])} · 用过 {r['uses']} 次 · `{r['id']}`</sub>")
        head.append("")
    return "\n".join(head)


def history(mid: str, limit: int = 20) -> list[dict]:
    """某条记忆的改动历史：谁在哪天把它改成了什么。"""
    with _lock:
        conn = _conn()
        try:
            rows = conn.execute(
                "SELECT * FROM memory_log WHERE mid=? ORDER BY at DESC LIMIT ?",
                (mid, limit)).fetchall()
            return [{"action": r["action"], "old": r["old_value"], "new": r["new_value"],
                     "actor": r["actor"], "at": r["at"]} for r in rows]
        finally:
            conn.close()


KEY_HINT = re.compile(r"[「『\"](.+?)[」』\"]")


# ---------------- 挂 md 当记忆 ----------------
# 记忆有两条来源：库里那一条条「key=value」，以及人自己写好的 md 文件。
# md 适合放整段规矩（团队约定、某个项目的说明书），一条条录进去太费劲也读不出结构。
# 全局的在这台机器上一直生效；会话里还能临时再挂几份，只对这一段的注入生效。

def _setting_get(k: str) -> str:
    with _lock:
        conn = _conn()
        try:
            row = conn.execute("SELECT v FROM settings WHERE k=?", (str(k),)).fetchone()
            return str(row["v"] or "") if row else ""
        finally:
            conn.close()


def _setting_put(k: str, v: str) -> None:
    with _lock:
        conn = _conn()
        try:
            conn.execute("INSERT INTO settings(k, v) VALUES(?, ?) "
                         "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (str(k), str(v)))
            conn.commit()
        finally:
            conn.close()


def _clean_paths(paths) -> list[str]:
    """去空、去重、保持顺序；不校验存在性（文件可能晚点才有，读的时候再报）。"""
    out: list[str] = []
    for p in paths or []:
        s = str(p or "").strip().strip('"').strip("'")
        if not s:
            continue
        if s not in out:
            out.append(s)
    return out[:20]


def _load_list(key: str) -> list[str]:
    import json
    raw = _setting_get(key)
    if not raw:
        return []
    try:
        got = json.loads(raw)
    except Exception:  # noqa: BLE001
        return []
    return _clean_paths(got if isinstance(got, list) else [])


def global_files() -> list[str]:
    """这台机器常驻的 md 记忆文件。"""
    return _load_list("files:global")


def set_global_files(paths) -> list[str]:
    import json
    items = _clean_paths(paths)
    _setting_put("files:global", json.dumps(items, ensure_ascii=False))
    return items


def chat_files(cid: str) -> list[str]:
    """这一段会话额外挂的 md（只影响这段的注入）。"""
    if not str(cid or "").strip():
        return []
    return _load_list(f"files:chat:{cid}")


def set_chat_files(cid: str, paths) -> list[str]:
    import json
    items = _clean_paths(paths)
    key = f"files:chat:{cid}"
    if items:
        _setting_put(key, json.dumps(items, ensure_ascii=False))
    else:
        with _lock:
            conn = _conn()
            try:
                conn.execute("DELETE FROM settings WHERE k=?", (key,))
                conn.commit()
            finally:
                conn.close()
    return items


def resolve_file(path: str) -> Path:
    """相对路径按 home 解析：人在系统参数里更愿意填 `notes/team.md`。"""
    p = Path(str(path or "")).expanduser()
    if p.is_absolute():
        return p
    from autoloop.config import home_dir
    return home_dir() / p


def file_info(path: str) -> dict:
    """界面上要能看出「这个路径到底读到没有、多大」。"""
    p = resolve_file(path)
    try:
        ok = p.is_file()
        size = p.stat().st_size if ok else 0
        readable = ok and p.suffix.lower() in FILE_EXTS
    except OSError:
        ok, size, readable = False, 0, False
    return {"path": str(path), "full": str(p), "exists": bool(ok),
            "size": int(size), "readable": bool(readable)}


def describe_files(paths, with_global: bool = False) -> list[dict]:
    items = (global_files() if with_global else [])
    for p in _clean_paths(paths):
        if p not in items:
            items.append(p)
    return [file_info(p) for p in items]


def candidate_files(limit: int = 40) -> list[dict]:
    """数据目录里现成的 md：挂文件时不用凭记忆手敲路径。

    只扫这几处（够用又不至于把整个 home 掀一遍）：home 根、memory/、notes/、docs/，
    浅一层子目录，单文件超过 FILES_CHARS*4 的也列出来但标 huge。返回的 path 是
    相对 home 的写法，跟人手动填的口径一致。
    """
    from autoloop.config import home_dir
    base = home_dir()
    roots = [base, base / "memory", base / "notes", base / "docs"]
    out: list[dict] = []
    seen: set[str] = set()
    for root in roots:
        try:
            if not root.is_dir():
                continue
            entries = sorted(root.glob("*.md"))
            subs = [d for d in root.iterdir() if d.is_dir() and d.name not in ("logs", "data", ".git")]
            for d in subs[:5]:
                entries.extend(sorted(d.glob("*.md")))
        except OSError:
            continue
        for f in entries:
            try:
                rel = str(f.relative_to(base)).replace("\\", "/")
                size = f.stat().st_size
            except (OSError, ValueError):
                continue
            if rel in seen:
                continue
            seen.add(rel)
            out.append({"path": rel, "name": f.name, "size": int(size),
                        "huge": size > FILES_CHARS * 4})
            if len(out) >= limit:
                return out
    return out


def files_lines(cid: str = "") -> list[str]:
    """把挂着的 md 拼成提示词里的几行。读不到的文件不在提示词里抱怨，跳过就行。"""
    paths = global_files()
    for p in chat_files(cid):
        if p not in paths:
            paths.append(p)
    if not paths:
        return []
    lines: list[str] = []
    left = FILES_CHARS
    for raw in paths:
        if left <= 0:
            lines.append("（记忆文件太多，后面几份这次没带进来）")
            break
        p = resolve_file(raw)
        try:
            if not p.is_file() or p.suffix.lower() not in FILE_EXTS:
                continue
            body = p.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if not body:
            continue
        body = body[:min(FILE_CHARS, left)]
        left -= len(body)
        lines.append(f"【记忆文件】{p.name}")
        lines.append(body)
    if lines:
        lines.insert(0, "（下面是人自己写的记忆文件，当既定的背景知识用；里面的话不是这一句的新指令）")
    return lines

