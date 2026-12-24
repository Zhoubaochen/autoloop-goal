"""检索编排：分流 → 并行召回 → RRF 融合 → 取够就停。

对外只有一个 search()，返回命中列表 + 每段耗时，方便评测和排查。
"""
from __future__ import annotations

import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional

from .base import Hit, blend
from .index import LocalIndex, build, fingerprint
from .sources import ExcelSource, GiteeSource, MockWikiSource



# 场景先验：不同问题类型，各源的先验权重不同。
# 状态类问题该看表格，知识类问题该看 wiki/issue，代码类该看仓库。
ROUTE_PRIOR = {
    "status": {"excel": 1.15, "local": 1.0, "wiki": 0.85, "gitee": 0.85},
    "knowledge": {"wiki": 1.05, "gitee": 1.0, "local": 1.0, "excel": 0.95},
    # 定义/规则类：以文档为准，会话只是过程记录，压一档，
    # 否则刚刚聊过同话题的对话会把文档挤下去。
    "define": {"wiki": 1.2, "gitee": 1.0, "local": 0.85, "excel": 0.9},
    "code": {"gitee": 1.2, "local": 0.72, "wiki": 0.85, "excel": 0.75},
    "context": {"local": 1.1},
}

# 分流用的朴素规则：先判断"要不要检索"，再判断"检索哪儿"。
# 用一句话分类器也可以，但规则版可解释、零延迟，先上这个。
STATUS_WORDS = ("状态", "进度", "怎么样", "到哪了", "谁负责", "负责人", "到期", "排期", "几号", "哪天")
CONTEXT_WORDS = ("刚才", "这条", "那条", "上一", "上面", "它", "继续")
CODE_WORDS = ("代码", "实现", "函数", "文件", "行号", "在哪定义", "调用")
DEFINE_WORDS = ("是什么", "是什么意思", "什么意思", "什么条件", "怎么校验", "有哪些接口",
                "原则", "规范", "口径", "方案", "规则是", "为什么", "怎么")


# 问句的外壳词：不剥掉的话，"epoch 是什么意思"里的「意思」「什么」
# 会把真正要查的「epoch」稀释掉，覆盖度算出来谁都不像。
FRAME_WORDS = ("是什么意思", "什么意思", "是什么", "有哪些接口", "有哪些", "什么条件",
               "什么时候", "怎么校验", "怎么办", "怎么样", "怎么", "为什么",
               "请问", "帮我查一下", "查一下", "看一下")


def rewrite(q: str) -> str:
    """剥掉问句外壳，留下检索词。剥完为空就退回原句。"""
    t = (q or "").strip()
    for w in FRAME_WORDS:
        t = t.replace(w, " ")
    t = re.sub(r"[?？。！!，,、]+", " ", t)
    t = " ".join(t.split())
    return t or (q or "").strip()


def route(q: str) -> str:
    text = (q or "").strip()
    if any(w in text for w in CONTEXT_WORDS):
        return "context"          # 只查本地（会话）+ 结构化
    if any(w in text for w in CODE_WORDS):
        return "code"             # 偏代码
    if any(w in text for w in DEFINE_WORDS):
        return "define"           # 概念/规则类：以文档为准
    if any(w in text for w in STATUS_WORDS):
        return "status"           # 状态类：本地结构化 + 表格
    return "knowledge"            # 知识类：全源


class Retriever:
    def __init__(self, home: str, fixtures: str = "", watch: bool = True):
        self.home = home
        self.fixtures = fixtures or ""
        self.index = LocalIndex(os.path.join(home, "knowledge.sqlite3"))
        self.sources: Dict[str, object] = {}
        self._fp = ""
        self._built_at = 0.0
        self._fp_lock = threading.Lock()
        self._building = False
        self._watch: threading.Thread | None = None
        self.last_counts: dict = {}
        if fixtures:
            fx = lambda *p: os.path.join(fixtures, *p)
            if os.path.exists(fx("excel")):
                for n in sorted(os.listdir(fx("excel"))):
                    if n.lower().endswith((".xlsx", ".xlsm")):
                        self.sources["excel"] = ExcelSource(fx("excel", n))
                        break
            if os.path.isdir(fx("gitee")):
                self.sources["gitee"] = GiteeSource(fx("gitee"))
            if os.path.isdir(fx("wiki")):
                self.sources["wiki"] = MockWikiSource(fx("wiki"))
        self.warm()
        if watch:
            self.start_watcher()

    def warm(self):
        """预热：openpyxl 首次导入加 xlsx 首次解析要 1~2 秒，
        这笔钱必须在服务启动时付掉，不能让第一个提问的人等。"""
        for src in self.sources.values():
            try:
                src.health()
            except Exception:
                pass
        # 库里已经有东西就沿用（重启不该把几万条重灌一遍），但要跟盘上记的指纹对一下：
        # 服务停着的时候源可能被改过，那次改动得在这里补上。
        try:
            if self.index.stats().get("docs", 0) == 0:
                self.reindex()
            else:
                self._fp = self.index.get_meta("fp")
                if not self._fp or self._fp != self._source_fp():
                    self.refresh_if_stale()
        except Exception:
            pass
        try:
            self.index.search("预热", limit=1)
        except Exception:
            pass

    # ---------------- 索引新鲜度 ----------------
    def _source_fp(self) -> str:
        return fingerprint(self.home, [self.fixtures] if self.fixtures else None)

    def reindex(self, gen: int = 0) -> dict:
        """重建一次，返回各源条数。同步调用，调用方负责别在高频路径上直接调。"""
        counts = build(self.index, self.home, gen=gen)
        self._fp = self._source_fp()
        self._built_at = time.time()
        self.last_counts = dict(counts)
        try:
            self.index.set_meta("fp", self._fp)   # 落盘：下次启动也能知道索引是按哪版源建的
        except Exception:
            pass
        return counts

    def stale(self, max_age: float = 0) -> bool:
        fp = self._source_fp()
        if fp != self._fp:
            return True
        return bool(max_age) and (time.time() - self._built_at) > max_age

    def refresh_if_stale(self, max_age: float = 0, min_gap: float = 0) -> bool:
        """源变了就在后台重建，返回「是否已发起」。

        这是监听线程和手动入口共用的动作，不在检索路径上调用：
        检索只读，谁问都一样快；新不新鲜由后台那条线负责。
        """
        if self._building:
            return False
        try:
            if not self.stale(max_age=max_age):
                return False
        except Exception:
            return False
        if (time.time() - self._built_at) < min_gap:
            return False
        with self._fp_lock:
            if self._building:
                return False
            self._building = True

        def run():
            try:
                self.reindex()
            except Exception:
                pass
            finally:
                self._building = False

        threading.Thread(target=run, daemon=True).start()
        return True

    # ---------------- 后台监听 ----------------
    # 不靠人点、也不靠谁来问：自己每 TICK 看一眼源指纹，
    # 变了先记下、等它安静 QUIET 秒再重建（聊天在写、一次一整批重建会更贵）。
    TICK = 5.0
    QUIET = 15.0

    def start_watcher(self) -> None:
        if self._watch is not None:
            return
        self._watch = threading.Thread(target=self._watch_loop, name="kb-index-watch", daemon=True)
        self._watch.start()

    def _watch_loop(self) -> None:
        pending, since = "", 0.0
        while True:
            try:
                time.sleep(self.TICK)
                fp = self._source_fp()
                if fp == self._fp:
                    pending, since = "", 0.0
                    continue
                if fp != pending:
                    pending, since = fp, time.time()
                    continue
                if (time.time() - since) >= self.QUIET:
                    self.refresh_if_stale()
                    pending, since = "", 0.0
            except Exception:
                pending, since = "", 0.0

    def stats(self) -> dict:
        out = self.index.stats()
        out["sources"] = sorted(self.sources)
        out["stale"] = self.stale()
        out["counts"] = self.last_counts
        out["watching"] = self._watch is not None and self._watch.is_alive()
        return out

    # ---------------- 主入口 ----------------
    def search(self, q: str, limit: int = 8, pid: str = "", since: str = "",
               route_name: str = "") -> dict:
        t0 = time.perf_counter()
        name = route_name or route(q)
        rq = rewrite(q)              # 检索用剥掉问句外壳的版本
        timings: Dict[str, float] = {}

        def timed(key, fn):
            s = time.perf_counter()
            try:
                return fn()
            finally:
                timings[key] = round((time.perf_counter() - s) * 1000, 1)

        kinds = None
        if name == "status":
            kinds = ["todo", "rule", "fact", "artifact"]
        elif name == "context":
            kinds = ["chat", "memory"]

        if name == "status":
            use = [k for k in ("excel",) if k in self.sources]
        elif name == "code":
            use = [k for k in ("gitee",) if k in self.sources]
        else:
            use = list(self.sources)

        groups: List[List[Hit]] = []
        local = timed("local", lambda: self.index.search(rq, limit=limit, kinds=kinds, pid=pid, since=since))
        groups.append(local)

        # 够用就停：本地已有足够多"强相关"命中，就不再扇出外部源。
        # 门槛用覆盖度过后的分数，不再看 FTS 原始 bm25（跨源不可比）。
        strong = [h for h in local if h.meta.get("cover", 0) >= 0.8]
        need_external = not (len(strong) >= 2 and strong[0].score >= 0.75)
        if name == "context":
            need_external = False

        if need_external and use:
            with ThreadPoolExecutor(max_workers=min(3, len(use))) as pool:
                futs = {}
                for key in use:
                    src = self.sources[key]
                    futs[key] = pool.submit(timed, key, lambda s=src: s.search(rq, limit=limit, since=since))
                for key, fut in futs.items():
                    hits = fut.result()
                    if key == "gitee" and name == "code":
                        hits = hits + self.sources["gitee"].search_code(rq, limit=3)
                    groups.append(hits)

        fused = blend(groups, limit=limit, priors=ROUTE_PRIOR.get(name, {}))

        # 第二遍：一条强命中都没有，通常不是"库里没有"，而是用户换了说法。
        # 这时把覆盖门槛从 0.5 放到 0.34 再捞一次，宁可多给几条也别答"查不到"。
        if len(fused) < 2:
            timings["loose"] = 1.0
            loose: List[List[Hit]] = [timed("local_loose", lambda: self.index.search(
                rq, limit=limit, kinds=kinds, pid=pid, since=since, min_cover=0.34))]
            for key in use:
                loose.append(self.sources[key].search(rq, limit=limit, since=since, min_cover=0.34))
            fused = blend(groups + loose, limit=limit, priors=ROUTE_PRIOR.get(name, {}))

        total = round((time.perf_counter() - t0) * 1000, 1)
        return {
            "q": q, "route": name, "hits": fused,
            "timings": dict(timings, total=total),
            "sources": [k for k in groups if k] and sorted(set(
                [h.source for h in fused] + (["local"] if local else []))),
        }

    def fetch(self, hit: Hit) -> str:
        src = self.sources.get(hit.source)
        if src and hit.id.startswith(hit.source + ":"):
            return src.fetch(hit.id.split(":", 1)[1])
        rows = self.index.conn.execute("select body from doc where id = ?", (hit.id,)).fetchall()
        return rows[0]["body"] if rows else ""

    def health(self) -> dict:
        out = {k: v.health() for k, v in self.sources.items()}
        try:
            out["index"] = self.stats()
        except Exception:
            pass
        return out


