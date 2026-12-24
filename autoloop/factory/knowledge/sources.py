"""三个外部知识源的替身实现。

接口和真源完全一致，接真东西时只换实现：
  - ExcelSource   ← 将来换 WPS 表格（按 sheet + range 取区域）
  - GiteeSource   ← 将来换 CNB（服务端 code search）
  - MockWikiSource← 将来换 Confluence（CQL）

为什么先用替身：先把「统一召回 + 融合 + 引用」这条链路验证对，
接真源只剩一个 HTTP 调用，风险和多花的时间都在网络和权限上。
"""
from __future__ import annotations

import json
import os
import re
from typing import List, Optional
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from html import unescape as html_unescape

from .base import Hit, KnowledgeSource, cover, q_tokens, relevance

CJK_TOKEN = re.compile(r"[\w\u4e00-\u9fff]+")


def _rank(q: str, text: str, trusted: str, ts: str = "", bonus: float = 0.0, min_cover: float = 0.5):
    """替身源统一打分：先算覆盖度，不够就丢，够就按同一量纲打分。

    返回 (分数, 覆盖度)，分数为 None 表示不该进榜。
    """
    cv = cover(q, text)
    if cv < min_cover:
        return None, cv
    return relevance(cv, trusted, ts, bonus), cv


OPEN_WORDS = ("未关闭", "没关闭", "还没关", "还开着", "待处理", "open", "未解决")
CLOSED_WORDS = ("已关闭", "关掉的", "已解决", "closed")


def _state_intent(q: str) -> str:
    """问「还有哪些没关」时，这是过滤条件，不是检索词。"""
    t = (q or "").lower()
    if any(w in t for w in OPEN_WORDS):
        return "open"
    if any(w in t for w in CLOSED_WORDS):
        return "closed"
    return ""


class ExcelSource(KnowledgeSource):
    """把一张 Excel 当成「WPS 表格」：sheet 摘要 + 按行召回，能定位到单元格区域。"""

    name = "excel"
    weight = 0.9

    def __init__(self, path: str):
        self.path = path
        self._cache: Optional[dict] = None
        self._people: Optional[list] = None

    PEOPLE_COLS = ("负责人", "成员", "owner", "Assignee", "执行人")

    def people(self) -> list:
        """表里出现过的人名。用来支撑「谁手上有什么活」这类按人问的问题——
        这类问题本质是过滤，靠文本匹配永远排不到前面。"""
        if self._people is not None:
            return self._people
        names = set()
        for data in self._load().values():
            header = data["header"]
            idx = [i for i, h in enumerate(header) if h in self.PEOPLE_COLS]
            for row in data["rows"]:
                for i in idx:
                    if i < len(row):
                        v = (row[i] or "").strip()
                        if 1 < len(v) <= 4:
                            names.add(v)
        self._people = sorted(names)
        return self._people

    def _load(self) -> dict:
        if self._cache is not None:
            return self._cache
        from openpyxl import load_workbook
        wb = load_workbook(self.path, read_only=True, data_only=True)
        sheets = {}
        for ws in wb.worksheets:
            rows = []
            for r in ws.iter_rows(values_only=True):
                cells = ["" if v is None else str(v).strip() for v in r]
                if any(cells):
                    rows.append(cells)
            if not rows:
                continue
            header = rows[0]
            sheets[ws.title] = {"header": header, "rows": rows[1:]}
        wb.close()
        self._cache = sheets
        return sheets

    def search(self, q: str, limit: int = 5, since: str = "", account: str = "", min_cover: float = 0.5) -> List[Hit]:
        out: List[Hit] = []
        asked = [n for n in self.people() if n in (q or "")]
        for sheet, data in self._load().items():
            header = data["header"]
            for i, row in enumerate(data["rows"], start=2):   # 第 1 行是表头
                # 用「列名: 值」拼一行，否则「风险」「负责人」这种只出现在表头里的词
                # 永远匹配不到数据行 —— 用户问的恰恰是这些列。
                cells = ["%s: %s" % (h, v) for h, v in zip(header, row) if v]
                line = "；".join(cells)
                bonus = 0.06 * cover(q, sheet) / 0.5 if sheet else 0.0
                if asked and any(n in line for n in asked):
                    bonus += 0.18          # 问的是这个人，就把他的行顶上来
                s, _cv = _rank(q, "%s\n%s" % (sheet, line), "user_pinned", "",
                               bonus, min_cover=min_cover)
                if s is None:
                    continue
                title = "%s · 第 %d 行" % (sheet, i)
                out.append(Hit(
                    id="excel:%s!%d" % (sheet, i), source="excel", title=title,
                    snippet=line[:180], ts=row[0] if row else "", score=s,
                    trusted="user_pinned",
                    url="file:///%s#%s!A%d" % (os.path.basename(self.path), sheet, i),
                    meta={"sheet": sheet, "row": i, "header": header},
                ))
        out.sort(key=lambda h: h.score, reverse=True)
        return out[:limit]

    def fetch(self, ext_id: str) -> str:
        """按 sheet!行 取整行（对应真源的「按 range 取区域」）。"""
        try:
            sheet, line = ext_id.split("!")
            row = self._load()[sheet]["rows"][int(line) - 2]
            header = self._load()[sheet]["header"]
            return "\n".join("%s: %s" % (h, v) for h, v in zip(header, row))
        except Exception:
            return ""

    def health(self) -> dict:
        try:
            return {"ok": True, "name": self.name, "sheets": list(self._load())}
        except Exception as e:
            return {"ok": False, "name": self.name, "err": str(e)}


class GiteeSource(KnowledgeSource):
    """用本地 fixture 模拟 Gitee：Issue/PR/文档按文本召回，代码按 grep 召回。

    真 CNB 有服务端 code search，这里 grep 的耗时**不能**用来推断上线延迟，
    只能用来验证召回和引用格式。
    """

    name = "gitee"
    weight = 1.0

    def __init__(self, root: str):
        self.root = root
        self._issues = self._load_json("issues.json", [])
        self._docs = self._load_docs()

    def _load_json(self, name: str, default):
        p = os.path.join(self.root, name)
        try:
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default

    def _load_docs(self) -> list:
        out = []
        for root, _d, files in os.walk(self.root):
            for n in files:
                if n.lower().endswith((".md", ".txt")):
                    p = os.path.join(root, n)
                    with open(p, "r", encoding="utf-8", errors="ignore") as f:
                        out.append({"path": os.path.relpath(p, self.root).replace("\\", "/"),
                                    "text": f.read()})
        return out

    def search(self, q: str, limit: int = 5, since: str = "", account: str = "", min_cover: float = 0.5) -> List[Hit]:
        out: List[Hit] = []
        # 状态类说法走「过滤」而不是「检索」：问"还没关闭的"时，
        # 正文里根本没有"关闭"两个字，靠文本匹配永远查不到。
        state = _state_intent(q)
        if state:
            pool = [it for it in self._issues if it.get("state") == state]
            pool.sort(key=lambda it: it.get("updated_at", ""), reverse=True)
            for it in pool[:limit]:
                out.append(Hit(
                    id="gitee:issue#%s" % it.get("number"), source="gitee",
                    title="#%s %s" % (it.get("number"), it.get("title", "")),
                    snippet=re.sub(r"\s+", " ", it.get("body", ""))[:180],
                    ts=it.get("updated_at", ""), score=0.9, trusted="worker_evidence",
                    url="https://gitee.com/%s/issues/I%s" % (it.get("repo", "autoloop"),
                                                             it.get("number")),
                    meta={"type": "issue", "state": it.get("state"), "filter": "state"},
                ))
            return out
        for it in self._issues:
            text = "%s\n%s" % (it.get("title", ""), it.get("body", ""))
            s, _cv = _rank(q, text, "worker_evidence", it.get("updated_at", ""), min_cover=min_cover)
            if s is None:
                continue
            out.append(Hit(
                id="gitee:issue#%s" % it.get("number"), source="gitee",
                title="#%s %s" % (it.get("number"), it.get("title", "")),
                snippet=re.sub(r"\s+", " ", it.get("body", ""))[:180],
                ts=it.get("updated_at", ""), score=s, trusted="worker_evidence",
                url="https://gitee.com/%s/issues/I%s" % (it.get("repo", "autoloop"),
                                                         it.get("number")),
                meta={"type": "issue", "state": it.get("state")},
            ))
        for d in self._docs:
            s, _cv = _rank(q, d["text"], "worker_evidence", min_cover=min_cover)
            if s is None:
                continue
            out.append(Hit(
                id="gitee:doc:%s" % d["path"], source="gitee", title=d["path"],
                snippet=re.sub(r"\s+", " ", d["text"])[:180], ts="",
                score=s, trusted="worker_evidence",
                url="https://gitee.com/autoloop/autoloop/blob/master/%s" % d["path"],
                meta={"type": "doc"},
            ))
        out.sort(key=lambda h: h.score, reverse=True)
        return out[:limit]

    def search_code(self, q: str, limit: int = 5, min_cover: float = 0.5) -> List[Hit]:
        """模拟 code search：按查询词命中的个数打分，真实现换成 CNB 的接口即可。

        不能拿整句话去 grep：「分享链接签名函数在哪」这种问法代码里永远不会
        出现，按词命中数排才有结果。
        """
        out: List[Hit] = []
        code_root = os.path.join(self.root, "code")
        if not os.path.isdir(code_root):
            return out
        toks = q_tokens(q)
        if not toks:
            return out
        for root, _d, files in os.walk(code_root):
            for n in files:
                if not n.endswith((".py", ".js", ".ts", ".go", ".java")):
                    continue
                p = os.path.join(root, n)
                rel = os.path.relpath(p, self.root).replace("\\", "/")
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    lines = f.readlines()
                body = "".join(lines)
                fcv = cover(q, body)
                if fcv >= min_cover:      # 文件级命中：问"在哪个文件"时这才是答案
                    out.append(Hit(
                        id="gitee:code:%s" % rel, source="gitee", title=rel,
                        snippet=re.sub(r"\s+", " ", body)[:180],
                        score=relevance(fcv, "worker_evidence", "", 0.04),
                        trusted="worker_evidence",
                        url="https://gitee.com/autoloop/autoloop/blob/master/%s" % rel,
                        meta={"type": "code_file", "cover": fcv},
                    ))
                for i, line in enumerate(lines, start=1):
                    cv = cover(q, line)
                    if cv < min_cover:
                        continue
                    out.append(Hit(
                        id="gitee:code:%s#L%d" % (rel, i), source="gitee",
                        title="%s:%d" % (rel, i), snippet=line.strip()[:180],
                        score=relevance(cv, "worker_evidence", "", 0.05),
                        trusted="worker_evidence",
                        url="https://gitee.com/autoloop/autoloop/blob/master/%s#L%d" % (rel, i),
                        meta={"type": "code", "cover": cv},
                    ))
        out.sort(key=lambda h: h.score, reverse=True)
        return out[:limit]

    def fetch(self, ext_id: str) -> str:
        """「看全文」：issue 给正文，文档给全文，代码给整份文件。

        没有这个的话卡片点开只有一句「取不到」——命中能看见了，理由看不见。
        """
        if ext_id.startswith("issue#"):
            n = ext_id.split("#", 1)[1]
            for it in self._issues:
                if str(it.get("number")) == n:
                    return "#%s %s\n状态: %s\n更新: %s\n作者: %s\n\n%s" % (
                        it.get("number"), it.get("title", ""), it.get("state", ""),
                        it.get("updated_at", ""), it.get("author", ""), it.get("body", ""))
            return ""
        if ext_id.startswith("doc:"):
            want = ext_id[4:]
            for d in self._docs:
                if d["path"] == want:
                    return d["text"]
            return ""
        if ext_id.startswith("code:"):
            rel = ext_id[5:].split("#L")[0]
            p = os.path.join(self.root, rel.replace("/", os.sep))
            try:
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    return f.read()
            except OSError:
                return ""
        return ""

    def health(self) -> dict:
        return {"ok": True, "name": self.name, "issues": len(self._issues),
                "docs": len(self._docs)}


class MockWikiSource(KnowledgeSource):
    """模拟 Confluence：只实现真实会用到的三种语义。

    text ~ "词" / lastModified > 日期 / space in (...)
    不做假 CQL 引擎 —— 那是在给测试写测试。
    """

    name = "wiki"
    weight = 1.0

    def __init__(self, root: str):
        self.root = root
        with open(os.path.join(root, "pages.json"), "r", encoding="utf-8") as f:
            self.pages = json.load(f)
        for p in self.pages:
            fp = os.path.join(root, p["file"])
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    p["body"] = f.read()
            except OSError:
                p["body"] = ""

    def search(self, q: str, limit: int = 5, since: str = "", account: str = "",
               space: str = "", min_cover: float = 0.5) -> List[Hit]:
        out: List[Hit] = []
        for p in self.pages:
            if space and p.get("space") != space:
                continue
            if since and p.get("updated", "") < since:
                continue
            text = "%s\n%s\n%s" % (p.get("title", ""), p.get("breadcrumb", ""), p.get("body", ""))
            s, _cv = _rank(q, text, "user_pinned", p.get("updated", ""), min_cover=min_cover)
            if s is None:
                continue
            out.append(Hit(
                id="wiki:%s" % p["id"], source="wiki",
                title=p["title"], snippet=re.sub(r"\s+", " ", p.get("body", ""))[:180],
                ts=p.get("updated", ""), score=s, trusted="user_pinned",
                url="%s/pages/%s" % (p.get("space", "wiki").lower(), p["id"]),
                meta={"space": p.get("space"), "breadcrumb": p.get("breadcrumb")},
            ))
        out.sort(key=lambda h: h.score, reverse=True)
        return out[:limit]

    def fetch(self, ext_id: str) -> str:
        for p in self.pages:
            if p["id"] == ext_id:
                return p.get("body", "")
        return ""

    def health(self) -> dict:
        return {"ok": True, "name": self.name, "pages": len(self.pages)}


# ------------------------------------------------------------------ Confluence
# storage format 里真正会出现在正文里的东西：宏（info/warning/code/note…）、
# 表格、页面引用。不处理的话，宏标题和表格内容会被当标签一起剥掉，
# 而「表格里的字段说明」「code 宏里的命令」恰好是最有检索价值的部分。


MACRO_BODY = re.compile(r"<ac:plain-text-body>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</ac:plain-text-body>", re.S)
MACRO_TITLE = re.compile(r'<ac:parameter ac:name="title">(.*?)</ac:parameter>', re.S)
PAGE_REF = re.compile(r'<ri:page[^>]*ri:content-title="([^"]*)"', re.S)
TABLE_ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)
TABLE_CELL = re.compile(r"<t[hd][^>]*>(.*?)</t[hd]>", re.S | re.I)


def storage_to_text(html: str) -> str:
    """把 Confluence storage format 转成能检索、能读的纯文本。

    表格按行摊平成 `a | b | c`——保留行列关系，比把所有单元格连成一串强得多；
    宏保留标题和正文（code 宏的正文就是命令本身，丢了等于没这条知识）。
    """
    t = html or ""
    t = MACRO_TITLE.sub(lambda m: "\n%s\n" % _strip_tags(m.group(1)), t)
    t = MACRO_BODY.sub(lambda m: "\n%s\n" % m.group(1), t)
    t = PAGE_REF.sub(lambda m: m.group(1), t)

    def _row(m):
        cells = [_strip_tags(c).strip() for c in TABLE_CELL.findall(m.group(1))]
        return "\n" + " | ".join(c for c in cells if c) + "\n"

    t = TABLE_ROW.sub(_row, t)
    t = re.sub(r"</(p|div|h[1-6]|li)>", "\n", t, flags=re.I)
    t = re.sub(r"<br\s*/?>", "\n", t, flags=re.I)
    t = re.sub(r"<[^>]+>", "", t)
    t = html_unescape(t)
    t = re.sub(r"[ \t\u00a0]+", " ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def _strip_tags(s: str) -> str:
    return html_unescape(re.sub(r"<[^>]+>", "", s or ""))


class ConfluenceError(RuntimeError):
    pass


class ConfluenceSource(KnowledgeSource):
    """真 Confluence（Cloud / Data Center 都这套 REST）。

    只用三个端点：
      - GET /rest/api/content/search?cql=…   ← 召回
      - GET /rest/api/content/{id}?expand=body.storage  ← 取正文
      - GET /rest/api/space                  ← 健康检查
    CQL 只拼我们能保证语义的子句：type = page、可选 space =、text ~、lastModified >=。
    拼不出来的过滤条件宁可不发，也不发一个自己都不确定的 CQL。

    本地联调用 scripts/confluence_mock.py（同样这三个端点 + 宏/表格结构）。
    """

    name = "wiki"
    weight = 1.0

    def __init__(self, base: str, token: str = "", space: str = "", timeout: float = 5.0,
                 spaces: Optional[List[str]] = None, body_cap: int = 800):
        self.base = (base or "").rstrip("/")
        for suffix in ("/rest/api", "/wiki/rest/api", "/rest"):
            if self.base.endswith(suffix):
                self.base = self.base[: -len(suffix)]
                break
        self.token = token or ""
        # 圈范围：只同步指定的空间。整站几万页时全量同步既慢又占盘，
        # 而且大部分空间跟这个团队的问题无关（HR/行政/历史归档）。
        keys = [s.strip() for s in (spaces or []) if (s or "").strip()]
        if not keys and (space or "").strip():
            keys = [space.strip()]
        self.spaces = keys
        self.space = keys[0] if len(keys) == 1 else ""
        # 进索引的正文只留前 N 字：索引是给「找得到」用的，不是给「读完」用的。
        # 真要读原文走 fetch()（看全文），那边不受这个限制。
        self.body_cap = int(body_cap or 0)
        self.timeout = timeout
        self.last_error = ""
        self._meta: Dict[str, dict] = {}   # id -> {title,url,ts}，给「看全文」补标题用

    # ---------- HTTP ----------
    def _get(self, path: str, params: dict = None) -> dict:
        url = self.base + path
        if params:
            url += ("&" if "?" in url else "?") + urlencode(params)
        req = Request(url, headers={"Accept": "application/json"})
        if self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        try:
            with urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read().decode("utf-8", "ignore") or "{}")
        except HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", "ignore")[:200]
            except Exception:  # noqa: BLE001
                pass
            raise ConfluenceError("HTTP %s %s" % (exc.code, body or exc.reason)) from exc
        except Exception as exc:  # noqa: BLE001 - 网络/超时都归到这里
            raise ConfluenceError(str(exc)) from exc

    # ---------- 语义 ----------
    def _cql(self, q: str, since: str = "") -> str:
        parts = ["type = page"]
        if len(self.spaces) == 1:
            parts.append('space = "%s"' % self.spaces[0].replace('"', ""))
        elif self.spaces:
            parts.append("space in (%s)" % ", ".join(
                '"%s"' % s.replace('"', "") for s in self.spaces))
        safe = (q or "").replace('"', " ").strip()
        if safe:
            parts.append('text ~ "%s"' % safe)
        if since:
            parts.append('lastModified >= "%s"' % since)
        return " and ".join(parts)

    @staticmethod
    def _hit(p: dict, base: str) -> Hit:
        body = ((p.get("body") or {}).get("storage") or {}).get("value") or ""
        text = storage_to_text(body)
        links = p.get("_links") or {}
        webui = links.get("webui") or "/pages/%s" % p.get("id")
        when = ((p.get("version") or {}).get("when") or "")[:10]
        space = (p.get("space") or {}).get("key") or ""
        return Hit(
            id="wiki:%s" % p.get("id"), source="wiki",
            title=p.get("title") or "", snippet=re.sub(r"\s+", " ", text)[:180],
            ts=when, score=0.0, trusted="user_pinned",
            url=base + webui,
            meta={"space": space, "page": p.get("id"), "text": text},
        )

    def search(self, q: str, limit: int = 5, since: str = "", account: str = "",
               min_cover: float = 0.5) -> List[Hit]:
        try:
            data = self._get("/rest/api/content/search", {
                "cql": self._cql(q, since), "limit": str(max(limit * 3, 10)),
                "expand": "body.storage,version,space",
            })
        except ConfluenceError as exc:
            self.last_error = str(exc)
            return []
        out: List[Hit] = []
        for p in data.get("results") or []:
            h = self._hit(p, self.base)
            text = h.meta.pop("text", "") or "%s\n%s" % (h.title, h.snippet)
            s, cv = _rank(q, "%s\n%s" % (h.title, text), "user_pinned", h.ts, min_cover=min_cover)
            if s is None:
                continue
            h.score, h.meta["cover"] = s, cv
            out.append(h)
        out.sort(key=lambda x: x.score, reverse=True)
        return out[:limit]

    def iter_pages(self, since: str = "", page_size: int = 100, max_pages: int = 0) -> List[dict]:
        """把整站页面拉下来灌索引（千级页面必须靠这条，不能每次提问都现查）。

        `since` 传上次同步时间就只拉改动过的页（增量）；首次同步或手动重建时传空。
        真 Confluence 的 `lastModified` 是日期，所以增量粒度是天——同一天内的改动
        靠下一页的 version.when 兜住（我们按页覆盖写，重复拉不会脏）。
        `max_pages` 是保险丝：真源上一旦出现翻页死循环（`_links.next` 指回自己），
        不设上限就会一直翻下去，把线程钉死。
        """
        out: List[dict] = []
        start = 0
        pages = 0
        while True:
            try:
                data = self._get("/rest/api/content/search", {
                    "cql": self._cql("", since), "start": str(start),
                    "limit": str(page_size), "expand": "body.storage,version,space",
                })
            except ConfluenceError as exc:
                self.last_error = str(exc)
                break
            rows = data.get("results") or []
            for p in rows:
                h = self._hit(p, self.base)
                text = h.meta.pop("text", "")
                self._meta[str(p.get("id") or "")] = {"title": h.title, "url": h.url, "ts": h.ts}
                body = text or h.snippet
                if self.body_cap:
                    body = body[: self.body_cap]
                out.append({"id": h.id, "kind": "wiki", "title": h.title,
                            "body": body, "ts": h.ts,
                            "url": h.url, "pid": (p.get("space") or {}).get("key") or "",
                            "trusted": "user_pinned"})
            pages += 1
            nxt = ((data.get("_links") or {}).get("next") or "")
            # 分页只看 _links.next。别用 size 判是否到头：真 Confluence 的 size 是
            # 「本页返回几条」，不是总数，拿它跟 start 比会第一页就退出（千级页面只灌进 100 条）。
            start += len(rows)
            if not rows or not nxt:
                break
            if max_pages and pages >= max_pages:
                self.last_error = "翻页超过上限 %d 页，先停下" % max_pages
                break
        return out

    def fetch(self, ext_id: str) -> str:
        try:
            p = self._get("/rest/api/content/%s" % ext_id, {"expand": "body.storage,version,space"})
        except ConfluenceError as exc:
            self.last_error = str(exc)
            return ""
        self._remember(p)
        body = ((p.get("body") or {}).get("storage") or {}).get("value") or ""
        return storage_to_text(body)

    def _remember(self, p: dict) -> None:
        pid = str(p.get("id") or "")
        if not pid:
            return
        h = self._hit(p, self.base)
        self._meta[pid] = {"title": h.title, "url": h.url, "ts": h.ts}

    def describe(self, ext_id: str) -> dict:
        """给「看全文」补标题和链接：外部源条目不在本地索引里，只能问源。"""
        pid = str(ext_id or "")
        if not pid:
            return {}
        hit = self._meta.get(pid)
        if hit:
            return hit
        try:
            p = self._get("/rest/api/content/%s" % pid, {"expand": "version,space"})
        except ConfluenceError as exc:
            self.last_error = str(exc)
            return {}
        self._remember(p)
        return self._meta.get(pid) or {}

    def health(self) -> dict:
        scope = {"spaces": list(self.spaces), "body_cap": self.body_cap}
        try:
            data = self._get("/rest/api/space", {"limit": "1"})
            return {"ok": True, "name": self.name, "base": self.base,
                    "spaces": data.get("size", len(data.get("results") or [])),
                    "scope": scope}
        except ConfluenceError as exc:
            return {"ok": False, "name": self.name, "base": self.base,
                    "scope": scope, "error": str(exc)[:200]}


