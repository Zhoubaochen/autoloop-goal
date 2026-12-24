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


