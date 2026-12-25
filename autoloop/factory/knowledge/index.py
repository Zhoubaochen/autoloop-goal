"""本地知识索引：SQLite FTS5，一条 doc 一行，中文用「单字切分 + 短语查询」近似子串匹配。

索引放在数据目录的 knowledge.sqlite3，不动业务库表结构；
每条 doc 带一个重建代号 gen，灌完把旧代的整批回收——既能更新内容，
又能让源里删掉的东西跟着消失，而且重建期间查询不会撞上空库。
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
        ts text, source text, trusted text, url text, gen integer)""",
    """create virtual table if not exists doc_fts using fts5(
        did unindexed, kind unindexed, pid unindexed, ts unindexed,
        stitle, sbody, tokenize='unicode61 remove_diacritics 2')""",
    "create table if not exists meta(k text primary key, v text)",
]

# 索引建在 gen 上，所以必须在补列之后建，老库才不会在这里炸
SCHEMA_INDEXES = [
    "create index if not exists doc_gen on doc(gen)",
    "create index if not exists doc_kind on doc(kind)",
    "create index if not exists doc_source_gen on doc(source, gen)",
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
        # 老库没有 gen 列：补上，老行留 gen=0，下一次重建（gen>=1）会把它们整批回收
        cols = {r["name"] for r in self.conn.execute("pragma table_info(doc)").fetchall()}
        if "gen" not in cols:
            self.conn.execute("alter table doc add column gen integer default 0")
        # 早期版本的行没有 source（老表根本没这列，补列后是 NULL）。
        # 按源回收是靠 source 过滤的，NULL 会被漏掉、永远留在库里，所以先归一。
        self.conn.execute("update doc set source = 'local' where source is null or source = ''")
        for sql in SCHEMA_INDEXES:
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
            url: str = "", gen: int = 0):
        body = body or ""
        with self.lock:
            # 先按 id 把上一次灌进去的那条捞出来删掉。只做 insert or replace 是不够的：
            # doc 表按主键替换了，doc_fts 却会再插一行，同一条内容在检索里出现两遍。
            self.conn.execute("delete from doc_fts where did = ?", (id,))
            self.conn.execute(
                "insert or replace into doc(id,kind,pid,title,body,ts,source,trusted,url,gen)"
                " values(?,?,?,?,?,?,?,?,?,?)",
                (id, kind, pid, title, body[:BODY_CAP], ts, source, trusted, url, gen or 0),
            )
            self.conn.execute(
                "insert into doc_fts(did,kind,pid,ts,stitle,sbody) values(?,?,?,?,?,?)",
                (id, kind, pid, ts, seg(title), seg(body[:BODY_CAP])),
            )

    def commit(self):
        with self.lock:
            self.conn.commit()

    # ---------- 版本（代）回收 ----------
    # 每次重建给一个越来越大的 gen；灌完把 gen 落后的整批删掉。
    # 这样「源里已经没了的东西」不会留下来，也不用先清空（清空会有一段空窗期，
    # 重建期间来查的人会看到半个库）。
    #
    # gen 按 source 分段。原因：本地数据一改就整库重建，重建上千页的 wiki 纯属陪跑；
    # 分开之后 excel 改一格只换 excel 的代号，wiki 那一代原地不动。
    def next_gen(self, source: str = "") -> int:
        with self.lock:
            if source:
                row = self.conn.execute(
                    "select coalesce(max(gen), 0) from doc where source = ?",
                    (source,)).fetchone()
            else:
                row = self.conn.execute("select coalesce(max(gen), 0) from doc").fetchone()
        return int(row[0] or 0) + 1

    def drop_older(self, gen: int, source: str = "") -> int:
        with self.lock:
            if source:
                stale = [r[0] for r in self.conn.execute(
                    "select id from doc where gen < ? and source = ?", (gen, source)).fetchall()]
            else:
                stale = [r[0] for r in self.conn.execute(
                    "select id from doc where gen < ?", (gen,)).fetchall()]
            if stale:
                self.conn.executemany("delete from doc_fts where did = ?",
                                      [(i,) for i in stale])
                self.conn.commit()
                if source:
                    self.conn.execute("delete from doc where gen < ? and source = ?",
                                      (gen, source))
                else:
                    self.conn.execute("delete from doc where gen < ?", (gen,))
            self.conn.commit()
        return len(stale)

    def count_source(self, source: str) -> int:
        with self.lock:
            row = self.conn.execute(
                "select count(*) from doc where source = ?", (source,)).fetchone()
        return int(row[0] or 0)

    def delete_source(self, source: str) -> int:
        with self.lock:
            ids = [r[0] for r in self.conn.execute(
                "select id from doc where source = ?", (source,)).fetchall()]
            if ids:
                self.conn.executemany("delete from doc_fts where did = ?", [(i,) for i in ids])
                self.conn.execute("delete from doc where source = ?", (source,))
            self.conn.commit()
        return len(ids)

    def stats(self) -> dict:
        with self.lock:
            rows = self.conn.execute(
                "select kind, count(*) c from doc group by kind order by c desc").fetchall()
            total = self.conn.execute("select count(*) from doc").fetchone()[0]
        return {"docs": int(total or 0), "by_kind": {r["kind"]: r["c"] for r in rows}}

    # ---------- 元信息 ----------
    def get_meta(self, key: str) -> str:
        with self.lock:
            row = self.conn.execute("select v from meta where k = ?", (key,)).fetchone()
        return row[0] if row else ""

    def set_meta(self, key: str, value: str) -> None:
        with self.lock:
            self.conn.execute("insert or replace into meta(k, v) values(?, ?)", (key, value))
            self.conn.commit()

    # ---------- 读 ----------
    def search(self, q: str, limit: int = 8, kinds: Optional[List[str]] = None,
               pid: str = "", since: str = "", min_cover: float = 0.5,
               exclude_kinds: Optional[List[str]] = None) -> List[Hit]:
        ph = phrase(q)
        if not ph:
            return []
        rows = self._match(ph, limit * 4, kinds, pid, since, exclude_kinds)
        # 短语命中的候选永远要再并一次「按词 OR」：只靠整串短语会把话说得不一样的
        # 正确文档整批挡在外面。实测问「epoch 作废是立即生效的吗」时，只有两条
        # 会话消息刚好一字不差，wiki 正文写的是「…立即生效的」，短语一条都不中，
        # 结果文档页整批消失、只剩自己聊过的话。
        loose = or_terms(q)
        if loose and loose != ph:
            seen = {r["did"] for r in rows}
            for r in self._match(loose, limit * 4, kinds, pid, since, exclude_kinds):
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

    def _match(self, expr: str, limit: int, kinds, pid, since, exclude_kinds=None):
        sql = ["select f.did, f.kind, f.pid, f.ts, d.title, d.body, d.source,"
               " d.trusted, d.url, bm25(doc_fts) as score",
               "from doc_fts f join doc d on d.id = f.did",
               "where doc_fts match ?"]
        args: list = [expr]
        if kinds:
            sql.append("and f.kind in (%s)" % ",".join("?" * len(kinds)))
            args += list(kinds)
        if exclude_kinds:
            sql.append("and f.kind not in (%s)" % ",".join("?" * len(exclude_kinds)))
            args += list(exclude_kinds)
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


# --------------------------------------------------------------------------
# 外部源写入：外部源的 doc 和本地 doc 存在同一张表，靠 source 区分
# --------------------------------------------------------------------------

def write_docs(idx: LocalIndex, docs: Iterable[dict], source: str, gen: int = 0) -> int:
    """把一批外部源文档写进索引（按 id 覆盖），返回写入条数。

    gen 传 0 表示「增量更新」：只动这几条，不动同一源的其它行。
    """
    n = 0
    for d in docs:
        idx.add(id=d["id"], kind=d.get("kind") or source, pid=d.get("pid") or "",
                title=d.get("title") or "", body=d.get("body") or "",
                ts=d.get("ts") or "", source=source,
                trusted=d.get("trusted") or "worker_evidence",
                url=d.get("url") or "", gen=gen or d.get("gen") or 0)
        n += 1
    idx.commit()
    return n


def replace_source(idx: LocalIndex, docs: Iterable[dict], source: str) -> dict:
    """整源替换：换一代写完再回收这一源的旧代，别的源不受影响。

    千级页面全量重灌一次是几十秒的活，所以只在首次同步和手动 reindex 时走这条；
    平时走 write_docs 增量补。
    """
    gen = idx.next_gen(source)
    docs = list(docs)
    n = write_docs(idx, docs, source, gen=gen)
    pruned = idx.drop_older(gen, source)
    return {"docs": n, "pruned": pruned, "gen": gen}


def build(idx: LocalIndex, home: str, gen: int = 0) -> dict:
    """重建本地索引，返回各来源的条数，方便一眼看出哪块没灌进去。

    不清空整表：给这一轮一个 gen，灌完再把 gen 落后的整批回收——
    源里已经删掉的东西就是这么消失的，而且重建期间查询不会看到半个库。
    """
    gen = gen or idx.next_gen("local")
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
            idx.add(gen=gen, id="chat:%s" % r["id"], kind="chat", pid=r["project"] or "",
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
                idx.add(gen=gen, id="fact:%s" % rid, kind="fact", title=str(kind), body=body,
                        ts=ts or "", trusted="worker_evidence", url="")
                counts["fact"] += 1
        except sqlite3.Error:
            pass
        c.close()

    # 待办
    for t in (_read_json(os.path.join(home, "todos.json"), {}) or {}).get("todos", []):
        idx.add(gen=gen, id="todo:%s" % t.get("id"), kind="todo", title=t.get("title") or "",
                body="%s %s" % (t.get("title") or "", t.get("note") or ""),
                ts=t.get("date") or "", trusted="user_pinned",
                url="/factory/chat#tab=cal&todo=%s" % (t.get("id") or ""))
        counts["todo"] += 1

    # 自动化规则
    for r in (_read_json(os.path.join(home, "rules.json"), {}) or {}).get("rules", []):
        idx.add(gen=gen, id="rule:%s" % (r.get("id") or r.get("name")), kind="rule",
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
                idx.add(gen=gen, id="memory:%s" % rid, kind="memory", title=mkey,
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
                idx.add(gen=gen, id="artifact:%s/%s" % (pid, name), kind="artifact", pid=pid,
                        title=name, body=body, ts="",
                        trusted="worker_evidence", url="/factory/artifact/%s/%s" % (pid, name))
                counts["artifact"] += 1

    idx.commit()
    # 灌完再回收：这一轮没写到的（源里删了、改了 id 的）到这里整批消失。
    # 只回收 local 这一代——外部源各有自己的代号，不能被本地重建顺手带走。
    counts["pruned"] = idx.drop_older(gen, "local")
    counts["gen"] = gen
    return counts


# --------------------------------------------------------------------------
# 新鲜度：源变了才重建
# --------------------------------------------------------------------------

def fingerprint(home: str, extra: Optional[List[str]] = None) -> str:
    """数据源的指纹：哪个文件/目录动过，指纹就变。

    只看 stat 不看内容——每次提问都读一遍库不现实。
    精度够用：写入一定会改 mtime，重启后 mtime 还在，不会白白重建。
    """
    parts = []
    for name in ("chat.sqlite3", "autoloop.db", "todos.json", "rules.json",
                 "memory.sqlite3", "artifacts"):
        p = os.path.join(home, name)
        try:
            st = os.stat(p)
            parts.append("%s:%d:%d" % (name, int(st.st_mtime), int(st.st_size)))
        except OSError:
            parts.append("%s:-" % name)
    for p in extra or []:
        try:
            st = os.stat(p)
            parts.append("%s:%d:%d" % (os.path.basename(p), int(st.st_mtime), int(st.st_size)))
        except OSError:
            continue
    return "|".join(parts)
