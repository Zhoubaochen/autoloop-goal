"""本地知识索引：SQLite FTS5，一条 doc 一行，中文用「单字切分 + 短语查询」近似子串匹配。

索引放在数据目录的 knowledge.sqlite3，不动业务库表结构；
重建是幂等的（先清空再灌），所以不需要触发器，也不会和线上库抢事务。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from typing import Iterable, List, Optional

from .base import Hit, cover, phrase, or_terms, relevance, seg

SCHEMA = [
    """create table if not exists doc(
        id text primary key, kind text, pid text, title text, body text,
        ts text, source text, trusted text, url text)""",
    """create virtual table if not exists doc_fts using fts5(
        did unindexed, kind unindexed, pid unindexed, ts unindexed,
        stitle, sbody, tokenize='unicode61 remove_diacritics 2')""",
]

TAG = re.compile(r"<[^>]+>")

# 不值得进索引的 kind：
#   job —— 存的是整段 job payload，开头就是几千字的系统提示词，
#   几乎能"覆盖"任何查询，实测会把真实知识全挤到第 6 名之后。
#   执行明细属于运行态，要查就看执行记录，不该进知识检索。
SKIP_KINDS = {"job"}

# 单条正文进索引的上限：再长的内容检索也用不上，还拖慢建索引。
BODY_CAP = 4000


def _strip_html(text: str) -> str:
    t = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text or "", flags=re.S | re.I)
    t = TAG.sub(" ", t)
    return re.sub(r"\s+", " ", t).strip()


class LocalIndex:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # check_same_thread=False：索引对象是进程级单例，预热在后台线程建、
        # 查询在 Flask 的请求线程用，sqlite 默认的连接归属检查会直接拦下来。
        # 并发读写由 self.lock 串行化——检索是读多写少，一把锁够用。
        self.lock = threading.Lock()
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        for sql in SCHEMA:
            self.conn.execute(sql)
        self.conn.commit()

    # ---------- 写 ----------
    def clear(self):
        with self.lock:
            self.conn.execute("delete from doc")
            self.conn.execute("delete from doc_fts")
            self.conn.commit()

    def add(self, *, id: str, kind: str, title: str, body: str, ts: str = "",
            pid: str = "", source: str = "local", trusted: str = "agent_claim",
            url: str = ""):
        body = body or ""
        with self.lock:
            self.conn.execute(
                "insert or replace into doc(id,kind,pid,title,body,ts,source,trusted,url)"
                " values(?,?,?,?,?,?,?,?,?)",
                (id, kind, pid, title, body[:BODY_CAP], ts, source, trusted, url),
            )
            self.conn.execute(
                "insert into doc_fts(did,kind,pid,ts,stitle,sbody) values(?,?,?,?,?,?)",
                (id, kind, pid, ts, seg(title), seg(body[:BODY_CAP])),
            )

    def commit(self):
        with self.lock:
            self.conn.commit()

    # ---------- 读 ----------
    def search(self, q: str, limit: int = 8, kinds: Optional[List[str]] = None,
               pid: str = "", since: str = "", min_cover: float = 0.5) -> List[Hit]:
        ph = phrase(q)
        if not ph:
            return []
        rows = self._match(ph, limit * 4, kinds, pid, since)
        if len(rows) < 2:
            loose = or_terms(q)
            if loose and loose != ph:
                seen = {r["did"] for r in rows}
                for r in self._match(loose, limit * 4, kinds, pid, since):
                    if r["did"] not in seen:
                        rows.append(r)
                        seen.add(r["did"])
        out = []
        for r in rows:
            body = r["body"] or ""
            cv = cover(q, "%s %s" % (r["title"] or "", body))
            # 覆盖度不够的一律丢掉：FTS 的 OR 兜底会把「只命中一个虚字」的
            # 消息也捞出来，不设门槛就会把真正的外部知识挤出榜单。
            if cv < min_cover:
                continue
            bonus = 0.06 if (pid and r["pid"] == pid) else 0.0
            out.append(Hit(
                id=r["did"], source=r["source"] or "local", title=r["title"] or "",
                snippet=self._snippet(body, q), ts=r["ts"] or "",
                url=r["url"] or "", trusted=r["trusted"] or "agent_claim",
                score=relevance(cv, r["trusted"] or "agent_claim", r["ts"] or "", bonus),
                meta={"kind": r["kind"], "pid": r["pid"], "cover": cv},
            ))
        out.sort(key=lambda h: h.score, reverse=True)
        return out[:limit]

    def _match(self, expr: str, limit: int, kinds, pid, since):
        sql = ["select f.did, f.kind, f.pid, f.ts, d.title, d.body, d.source,"
               " d.trusted, d.url, bm25(doc_fts) as score",
               "from doc_fts f join doc d on d.id = f.did",
               "where doc_fts match ?"]
        args: list = [expr]
        if kinds:
            sql.append("and f.kind in (%s)" % ",".join("?" * len(kinds)))
            args += list(kinds)
        if pid:
            sql.append("and (f.pid = ? or f.pid = '')")
            args.append(pid)
        if since:
            sql.append("and f.ts >= ?")
            args.append(since)
        sql.append("order by score limit ?")
        args.append(limit)
        try:
            with self.lock:
                return [dict(r) for r in self.conn.execute(" ".join(sql), args)]
        except sqlite3.OperationalError:
            return []

    @staticmethod
    def _snippet(body: str, q: str, width: int = 150) -> str:
        text = re.sub(r"\s+", " ", body or "")
        key = (q or "").strip()
        idx = text.find(key) if key else -1
        if idx < 0:
            return text[:width]
        start = max(0, idx - 40)
        return ("…" if start else "") + text[start:start + width]


# --------------------------------------------------------------------------
# 从现有数据里灌索引
# --------------------------------------------------------------------------

def _read_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def build(idx: LocalIndex, home: str) -> dict:
    """重建本地索引，返回各来源的条数，方便一眼看出哪块没灌进去。"""
    idx.clear()
    counts = {"chat": 0, "fact": 0, "todo": 0, "rule": 0, "memory": 0, "artifact": 0}

    # 会话消息（人说的算拍板，agent 说的算推断）
    db = os.path.join(home, "chat.sqlite3")
    if os.path.exists(db):
        c = sqlite3.connect("file:%s?mode=ro" % db.replace("\\", "/"), uri=True)
        c.row_factory = sqlite3.Row
        try:
            rows = c.execute(
                "select m.id, m.chat_id, m.role, m.content, m.ts, c.title, c.project"
                " from messages m join chats c on c.id = m.chat_id"
                " order by m.id").fetchall()
        except sqlite3.Error:
            rows = []
        for r in rows:
            body = (r["content"] or "").strip()
            if not body:
                continue
            idx.add(id="chat:%s" % r["id"], kind="chat", pid=r["project"] or "",
                    title="%s · %s" % (r["title"] or "会话", "我" if r["role"] == "user" else "agent"),
                    body=body, ts=r["ts"] or "",
                    trusted="user_pinned" if r["role"] == "user" else "agent_claim",
                    url="/factory/chat#c=%s" % r["chat_id"])
            counts["chat"] += 1
        c.close()

    # 事实流
    db = os.path.join(home, "autoloop.db")
    if os.path.exists(db):
        c = sqlite3.connect("file:%s?mode=ro" % db.replace("\\", "/"), uri=True)
        seen = set()
        try:
            for rid, ts, kind, payload in c.execute("select id, ts, kind, payload from facts"):
                if (kind or "") in SKIP_KINDS:
                    counts["skipped"] = counts.get("skipped", 0) + 1
                    continue
                body = str(payload or "")[:BODY_CAP]
                h = hash((kind, body))
                if h in seen:                 # 同一条通知重复几十次，只留一条
                    counts["skipped"] = counts.get("skipped", 0) + 1
                    continue
                seen.add(h)
                idx.add(id="fact:%s" % rid, kind="fact", title=str(kind), body=body,
                        ts=ts or "", trusted="worker_evidence", url="")
                counts["fact"] += 1
        except sqlite3.Error:
            pass
        c.close()

    # 待办
    for t in (_read_json(os.path.join(home, "todos.json"), {}) or {}).get("todos", []):
        idx.add(id="todo:%s" % t.get("id"), kind="todo", title=t.get("title") or "",
                body="%s %s" % (t.get("title") or "", t.get("note") or ""),
                ts=t.get("date") or "", trusted="user_pinned",
                url="/factory/chat#tab=cal&todo=%s" % (t.get("id") or ""))
        counts["todo"] += 1

    # 自动化规则
    for r in (_read_json(os.path.join(home, "rules.json"), {}) or {}).get("rules", []):
        idx.add(id="rule:%s" % (r.get("id") or r.get("name")), kind="rule",
                title=r.get("name") or "", body=json.dumps(r, ensure_ascii=False)[:4000],
                ts=r.get("updated") or "", trusted="user_pinned", url="/?panel=rules")
        counts["rule"] += 1

    # 长期记忆
    db = os.path.join(home, "memory.sqlite3")
    if os.path.exists(db):
        c = sqlite3.connect("file:%s?mode=ro" % db.replace("\\", "/"), uri=True)
        try:
            for rid, scope, mkey, mval, pinned in c.execute(
                    "select id, scope, mkey, mvalue, pinned from memory"):
                idx.add(id="memory:%s" % rid, kind="memory", title=mkey,
                        body=mval, ts="", trusted="user_pinned" if pinned else "agent_claim",
                        url="/factory/chat#mem")
                counts["memory"] += 1
        except sqlite3.Error:
            pass
        c.close()

    # 交付物
    art_root = os.path.join(home, "artifacts")
    if os.path.isdir(art_root):
        for root, _dirs, files in os.walk(art_root):
            for name in files:
                if not name.lower().endswith((".html", ".md", ".txt", ".csv")):
                    continue
                p = os.path.join(root, name)
                pid = os.path.basename(os.path.dirname(p))
                try:
                    with open(p, "r", encoding="utf-8", errors="ignore") as f:
                        raw = f.read(20000)
                except OSError:
                    continue
                body = _strip_html(raw) if name.lower().endswith(".html") else raw
                idx.add(id="artifact:%s/%s" % (pid, name), kind="artifact", pid=pid,
                        title=name, body=body, ts="",
                        trusted="worker_evidence", url="/factory/artifact/%s/%s" % (pid, name))
                counts["artifact"] += 1

    idx.commit()
    return counts
