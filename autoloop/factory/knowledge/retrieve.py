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

from .base import Hit, blend, trim_chat
from .index import LocalIndex, build, fingerprint, replace_source, write_docs
from .sources import ConfluenceSource, ExcelSource, GiteeSource, MockWikiSource
from . import terms as terms_mod


def _stamp() -> str:
    """同步游标：Confluence 的 lastModified 认日期，这里给到日期就够。"""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())



# 场景先验：不同问题类型，各源的先验权重不同。
# 状态类问题该看表格，知识类问题该看 wiki/issue，代码类该看仓库。
ROUTE_PRIOR = {
    "status": {"excel": 1.15, "local": 1.0, "wiki": 0.85, "gitee": 0.85},
    "knowledge": {"wiki": 1.05, "gitee": 1.0, "local": 1.0, "excel": 0.95},
    # 定义/规则类：以文档为准，会话只是过程记录，压一档，
    # 否则刚刚聊过同话题的对话会把文档挤下去。
    "define": {"wiki": 1.2, "gitee": 1.0, "local": 0.85, "excel": 0.9},
    "code": {"gitee": 1.2, "local": 0.72, "wiki": 0.85, "excel": 0.75},
    "context": {"local": 1.1, "wiki": 1.0, "gitee": 0.9},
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
        self._syncing = False
        self._sync_lock = threading.Lock()
        self.last_sync = 0.0
        self.last_counts: dict = {}
        self.terms: dict | None = None   # None = 还没读盘，读一次就缓存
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
        # 有 Confluence 配置就用真接口（云端/DC/本地 mock 都是这套 REST），
        # 没有才退回 fixtures 里的 md 替身——离线开发和评测不该依赖网络。
        base = os.environ.get("AUTOLOOP_KB_CONFLUENCE_BASE", "").strip()
        if base:
            # 圈范围：AUTOLOOP_KB_CONFLUENCE_SPACES 逗号分隔，不填就只看 SPACE 那一个。
            # 上万页的站点上全量同步没必要：索引是按"这个团队会问的问题"建的，
            # 不是把公司 wiki 搬一份。
            raw = os.environ.get("AUTOLOOP_KB_CONFLUENCE_SPACES", "").strip()
            spaces = [s.strip() for s in raw.split(",") if s.strip()]
            try:
                body_cap = int(os.environ.get("AUTOLOOP_KB_INDEX_BODY_CAP", "800") or 800)
            except ValueError:
                body_cap = 800
            self.sources["wiki"] = ConfluenceSource(
                base,
                token=os.environ.get("AUTOLOOP_KB_CONFLUENCE_TOKEN", "").strip(),
                space=os.environ.get("AUTOLOOP_KB_CONFLUENCE_SPACE", "").strip(),
                spaces=spaces,
                body_cap=body_cap,
            )
        # 单轮同步的页数上限（保险丝）：真源上万一 _links.next 指回自己，
        # 没这道闸就会一直翻页把同步线程钉死。
        try:
            self.max_pages = int(os.environ.get("AUTOLOOP_KB_MAX_PAGES", "0") or 0)
        except ValueError:
            self.max_pages = 0
        self.warm()
        if watch:
            self.start_watcher()

    def reload_terms(self) -> dict:
        """改完词表让检索立刻生效，不用重启服务。"""
        try:
            self.terms = terms_mod.load(self.home)
        except Exception:      # noqa: BLE001
            self.terms = {}
        return self.terms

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
        # 外部源还没进过索引（首次启动 / 换了新数据目录）：后台拉一次，不挡启动。
        # 真源上千页时这一步要几十秒，绝不能放在 warm() 里同步做。
        try:
            if any(not self.synced(k) for k in self._syncable()):
                self._sync_in_background()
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
                # 外部源：按间隔在后台拉增量，不占请求路径
                if (time.time() - self.last_sync) >= self.SYNC_EVERY:
                    self._sync_in_background()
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

    # ---------------- 外部源同步 ----------------
    # wiki 是千级页面，不能每次提问都拿 CQL 现查：页面灌进索引，查询只读本地表；
    # 后台每 SYNC_EVERY 秒拉一次「上次同步之后改过的页」，第一轮全量。
    # 删页靠 force 全量重建回收，增量只负责新增和改过。
    SYNC_EVERY = 600.0

    def _syncable(self) -> Dict[str, object]:
        return {k: v for k, v in self.sources.items() if hasattr(v, "iter_pages")}

    def synced(self, key: str) -> bool:
        try:
            return bool(self.index.get_meta("sync:" + key))
        except Exception:
            return False

    def sync_external(self, force: bool = False, page_size: int = 100) -> dict:
        """把外部源同步进索引。返回各源条数；任何单源失败都不影响其它源。

        整轮串行：启动时后台会自动拉一次，手动点同步/重建又可能同时进来。
        两轮 replace_source 交错会互相把对方的代回收掉，表现为「1200 页只剩 1000 条」。
        """
        with self._sync_lock:
            out: Dict[str, dict] = {}
            for key, src in self._syncable().items():
                since = "" if force else self.index.get_meta("sync:" + key)
                try:
                    docs = src.iter_pages(since=since, page_size=page_size,
                                          max_pages=self.max_pages)
                except Exception as exc:  # noqa: BLE001 - 单个源挂了不该拖垮整轮
                    out[key] = {"error": str(exc)[:140]}
                    continue
                docs = [d for d in docs if d.get("id") and (d.get("body") or d.get("title"))]
                first = force or not self.synced(key)
                if first:
                    res = replace_source(self.index, docs, key)
                else:
                    res = {"docs": write_docs(self.index, docs, key), "pruned": 0, "gen": 0}
                res["first"] = first
                out[key] = res
                self.index.set_meta("sync:" + key, _stamp())
            if out:
                self.last_sync = time.time()
            return out

    def _sync_in_background(self, force: bool = False) -> None:
        if self._syncing:
            return
        self._syncing = True

        def run():
            try:
                self.sync_external(force=force)
            except Exception:
                pass
            finally:
                self._syncing = False

        threading.Thread(target=run, name="kb-ext-sync", daemon=True).start()

    def sync_async(self, force: bool = False) -> bool:
        if self._syncing:
            return False
        self._sync_in_background(force=force)
        return True

    def stats(self) -> dict:
        out = self.index.stats()
        out["sources"] = sorted(self.sources)
        out["stale"] = self.stale()
        out["counts"] = self.last_counts
        out["watching"] = self._watch is not None and self._watch.is_alive()
        out["synced"] = {k: self.synced(k) for k in self._syncable()}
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
        # 会话默认不参与检索：人问一句，捞回来的常是自己以前说过的话（用词一样，
        # 分数常到 0.9+），把表格/文档整批挤出榜单——这就是「净召回没用的会话」。
        # 只有「刚才那个」「上面说的」这类上下文追问才看会话，其余一律排除。
        excl: Optional[List[str]] = ["chat"]
        if name == "status":
            kinds = ["todo", "rule", "fact", "artifact"]
        elif name == "context":
            kinds = ["chat", "memory"]
            excl = None

        if name == "status":
            use = [k for k in ("excel",) if k in self.sources]
        elif name == "code":
            # 代码类问题不止在仓库里：接口长什么样、规范怎么写多半在 wiki。
            # 早先这里只查 gitee，「挂 md 用哪个接口」这种题就永远找不到 wiki 页。
            use = [k for k in ("gitee", "wiki") if k in self.sources]
        else:
            use = list(self.sources)

        groups: List[List[Hit]] = []
        local = timed("local", lambda: self.index.search(rq, limit=limit, kinds=kinds, pid=pid, since=since,
                                                         exclude_kinds=excl))
        groups.append(local)

        # 够用就停：本地已有足够多"强相关"命中，就不再扇出外部源。
        # 门槛用覆盖度过后的分数，不再看 FTS 原始 bm25（跨源不可比）。
        strong = [h for h in local if h.meta.get("cover", 0) >= 0.8]
        need_external = not (len(strong) >= 2 and strong[0].score >= 0.75)
        # context（「刚才那个」「上面说的」）以前完全不查外部源：一旦问句里带个
        # 「想/要」被判成上下文，wiki 就整个不参与了，答案是空的。上下文只在
        # 本地有强命中时才敢不查外部，否则一样要找出处。

        if need_external and use:
            # 已经灌进索引的源不再现查：wiki 上千页时每次都打 CQL 会把问答拖到几百毫秒，
            # 而且源一挂就什么都查不到。索引里那份就是它的缓存，后台按 SYNC_EVERY 续。
            live = [k for k in use if not self.synced(k)]
            self._last_live = live
            if live:
                with ThreadPoolExecutor(max_workers=min(3, len(live))) as pool:
                    futs = {}
                    for key in live:
                        src = self.sources[key]
                        futs[key] = pool.submit(timed, key, lambda s=src: s.search(rq, limit=limit, since=since))
                    for key, fut in futs.items():
                        hits = fut.result()
                        if key == "gitee" and name == "code":
                            hits = hits + self.sources["gitee"].search_code(rq, limit=3)
                        groups.append(hits)
            else:
                self._last_live = []

        # 别名扩展：词表里「用户怎么说 → 文档怎么写」那一小撮黑话。
        # 只在确实没捞到东西时才花这笔钱，命中打 0.85 折排后面——别名的证据力
        # 天生比原词弱一级，不该把原词的正主挤下去。
        alias_used: List[str] = []
        try:
            if self.terms is None:
                self.terms = terms_mod.load(self.home)     # 读一次就常驻；改词表后 reload_terms()
            table = self.terms if isinstance(self.terms, dict) else {}
            alias_used = terms_mod.lookup(table, rq)
        except Exception:      # noqa: BLE001 - 词表读坏了不能影响检索
            alias_used = []
        if alias_used:
            local_top = max([float(h.score or 0) for h in local] or [0.0])
            if len(local) < 2 or local_top < 0.75:
                extra: List[Hit] = []
                seen_ids = {h.id for h in local}
                for word in alias_used[:4]:
                    try:
                        rows = self.index.search(word, limit=limit, kinds=kinds, pid=pid,
                                                 since=since, exclude_kinds=excl,
                                                 min_cover=0.3)
                    except Exception:      # noqa: BLE001
                        continue
                    for h in rows:
                        if h.id in seen_ids:
                            continue
                        seen_ids.add(h.id)
                        h.score = float(h.score or 0) * terms_mod.DEFAULT_DISCOUNT
                        h.meta = dict(h.meta or {}, via_alias=word)
                        extra.append(h)
                if extra:
                    groups.append(extra)

        fused = blend(groups, limit=limit, priors=ROUTE_PRIOR.get(name, {}))

        # 第二遍：一条强命中都没有，通常不是"库里没有"，而是用户换了说法。
        # 这时把覆盖门槛从 0.5 放到 0.34 再捞一次，宁可多给几条也别答"查不到"。
        # 索引化之后本地就是全量，放宽只放宽本地这一轮。
        if len(fused) < 2:
            timings["loose"] = 1.0
            loose: List[List[Hit]] = [timed("local_loose", lambda: self.index.search(
                rq, limit=limit, kinds=kinds, pid=pid, since=since, min_cover=0.34,
                exclude_kinds=excl))]
            for key in (getattr(self, "_last_live", []) or []):
                try:
                    loose.append(self.sources[key].search(rq, limit=limit, since=since, min_cover=0.34))
                except Exception:
                    pass
            fused = blend(groups + loose, limit=limit, priors=ROUTE_PRIOR.get(name, {}))

        # 去重：同一个 id 可能既来自索引又来自实时查询，只留分高的那条，
        # 否则同一张卡片在结果里出现两次。
        if fused:
            best: Dict[str, Hit] = {}
            for h in fused:
                cur = best.get(h.id)
                if cur is None or (h.score or 0) > (cur.score or 0):
                    best[h.id] = h
            fused = sorted(best.values(), key=lambda h: h.score or 0, reverse=True)

        # 会话抢位：同一个问题问过几遍，就有几条一字不差的会话消息排在文档前面，
        # 卡片一屏全是「我之前说过的话」。会话是过程记录，不是结论——最多留两条，
        # 而且内容重复的只留一条。
        fused = trim_chat(fused, keep=2)
        fused = fused[:limit]

        total = round((time.perf_counter() - t0) * 1000, 1)
        return {
            "q": q, "route": name, "hits": fused, "alias": alias_used,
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

    def describe(self, hit: Hit) -> Dict[str, str]:
        """外部源条目的标题/链接。它们不在本地索引里（索引只存本机数据），
        只能回头问源；本地条目返回空，交给索引里的行去答。"""
        src = self.sources.get(hit.source)
        fn = getattr(src, "describe", None) if src else None
        if not fn or not hit.id.startswith((hit.source or "") + ":"):
            return {}
        try:
            return fn(hit.id.split(":", 1)[1]) or {}
        except Exception:  # noqa: BLE001 - 补标题失败不该影响看全文
            return {}

    def health(self) -> dict:
        out = {k: v.health() for k, v in self.sources.items()}
        try:
            out["index"] = self.stats()
        except Exception:
            pass
        return out


