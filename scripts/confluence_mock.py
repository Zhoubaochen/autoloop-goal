"""本地 Confluence 兼容 mock：只实现我们适配器真正用到的 REST 形状，够真就有价值。

为什么不用真 Confluence 装一个：
  - 新客户已经买不到 Data Center 许可，2026-03-30 起自助试用也关了，2029 全线停产；
  - 而我们的适配器只依赖 3 个端点（内容检索 / 单页取正文 / 空间列表），
    自己实现反而能精确造边界：空结果、分页、鉴权失败、未知 CQL 子句。

它跟 fixtures 里的 md 替身不是一回事：md 替身是「内存里的假数据」，
这个 mock 走真 HTTP、真 Bearer 头、真 storage-format HTML（含宏与表格），
所以 ConfluenceSource 的解析、分页、错误处理都能被测到。

跑法：
    python scripts/confluence_mock.py --port 8099 --token devtoken
    curl -H "Authorization: Bearer devtoken" \
      "http://127.0.0.1:8099/wiki/rest/api/content/search?cql=type%20%3D%20page%20and%20text%20~%20%22epoch%22"

数据：knowledge/fixtures/wiki/pages.json + *.md，外加 extra_storage.json 里
给部分页面补充的真实 Confluence 结构（宏、表格），因为这些结构在 md 里表达不出来。
"""
from __future__ import annotations

import argparse
import json
import os
import re
from html import escape
from urllib.parse import urlparse

from flask import Flask, jsonify, request

DEFAULT_ROOT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "knowledge", "fixtures", "wiki")


# ---------------------------------------------------------------- md → storage


INLINE_CODE = re.compile(r"`([^`]+)`")
BOLD = re.compile(r"\*\*([^*]+)\*\*")


def _inline(text: str) -> str:
    t = escape(text)
    t = INLINE_CODE.sub(r"<code>\1</code>", t)
    t = BOLD.sub(r"<strong>\1</strong>", t)
    return t


def md_to_storage(md: str) -> str:
    """把 fixture 里的纯文本 md 转成 Confluence storage format。

    只认这几种：段落、`code`、**粗体**。转不了的按段落原样保留——
    mock 的任务是「形状像真 Confluence」，不是当 Markdown 渲染器。
    """
    out = []
    for raw in (md or "").splitlines():
        line = raw.rstrip()
        if not line:
            continue
        if line.startswith("# "):
            out.append("<h1>%s</h1>" % _inline(line[2:]))
        elif line.startswith("## "):
            out.append("<h2>%s</h2>" % _inline(line[3:]))
        elif line.startswith("- "):
            out.append("<ul><li>%s</li></ul>" % _inline(line[2:]))
        else:
            out.append("<p>%s</p>" % _inline(line))
    return "".join(out)


# ---------------------------------------------------------------- 假 CQL


class CqlError(ValueError):
    pass


CLAUSE = re.compile(
    r"""(?P<field>type|space|title|text|label|lastModified|created)\s*
        (?P<op>=|!=|~|in|not\s+in|>=|<=|>|<)\s*
        (?P<val>"[^"]*"|\([^)]*\)|[^\s)]+)""",
    re.I | re.X)


def parse_cql(cql: str) -> dict:
    """解析我们支持的那一小撮 CQL。

    不认识的子句直接报 400，而不是悄悄忽略——悄悄忽略会让适配器里
    「写了但没生效」的过滤条件一直藏着，测试也发现不了。
    """
    text = " ".join((cql or "").split())
    if not text:
        raise CqlError("cql 不能为空")
    clauses = {}
    pos = 0
    while pos < len(text):
        chunk = text[pos:].lstrip()
        pos = len(text) - len(chunk)
        if not chunk:
            break
        if chunk.lower().startswith("and "):
            pos += 4
            continue
        m = CLAUSE.match(chunk)
        if not m:
            raise CqlError("不支持的 CQL 片段：%s" % chunk[:40])
        field = m.group("field").lower()
        op = re.sub(r"\s+", " ", m.group("op").lower())
        val = m.group("val")
        if val.startswith('"') and val.endswith('"'):
            val = val[1:-1]
        elif val.startswith("("):
            val = [v.strip().strip('"') for v in val[1:-1].split(",") if v.strip()]
        if field in clauses:
            raise CqlError("重复的子句：%s" % field)
        clauses[field] = (op, val)
        pos += m.end()
    return clauses


TOKEN = re.compile(r"[a-z0-9_]+|[\u3400-\u4dbf\u4e00-\u9fff]")


def _tokens(s: str):
    return TOKEN.findall((s or "").lower())


def _match_ratio(q: str, hay: str) -> float:
    toks = set(_tokens(q))
    if not toks:
        return 1.0
    return len(toks & set(_tokens(hay))) / float(len(toks))


def _text_match(q: str, hay: str, floor: float = 0.0) -> bool:
    """模拟 CQL 的 text ~ 语义：分词后只要有关键词命中就算候选（OR），按命中比例排序。

    真 Confluence 底下是 Lucene + 相关度打分：多词默认是 OR 语义，返回一批
    候选再按 score 排，不是「必须全部命中」，也不是整串 substring。
    早先两种写法都被现实否掉了：
      - 整串 substring：问句永远匹配不上，适配器在真源上能跑、在 mock 上全挂；
      - 严格/高比例 AND：「里」「哪些」「字段」这类虚词会把正确的页筛掉
        （p009 正文只有「记录/审计/路径」，压根没有「字段」二字）。
    所以这里只做「有没有沾边」的粗筛，够不够相关交给调用方的覆盖度打分。
    """
    return _match_ratio(q, hay) > floor


def match_cql(page: dict, body: str, clauses: dict) -> bool:
    for field, (op, val) in clauses.items():
        if field == "type":
            if op == "=" and str(val).lower() != "page":
                return False
        elif field == "space":
            keys = val if isinstance(val, list) else [val]
            if op in ("=", "in") and page.get("space") not in keys:
                return False
            if op in ("!=", "not in") and page.get("space") in keys:
                return False
        elif field == "text":
            if not _text_match(str(val), page.get("title", "") + "\n" + body):
                return False
        elif field == "title":
            if not _text_match(str(val), page.get("title", "")):
                return False
        elif field in ("lastmodified", "created"):
            key = "updated"
            if op == ">=" and page.get(key, "") < str(val):
                return False
            if op == "<=" and page.get(key, "") > str(val):
                return False
        elif field == "label":
            if str(val) not in (page.get("labels") or []):
                return False
    return True


# ---------------------------------------------------------------- app


def _load(root: str):
    with open(os.path.join(root, "pages.json"), "r", encoding="utf-8") as f:
        pages = json.load(f)
    extra = {}
    ep = os.path.join(root, "extra_storage.json")
    if os.path.exists(ep):
        with open(ep, "r", encoding="utf-8") as f:
            extra = json.load(f)
    for p in pages:
        try:
            with open(os.path.join(root, p["file"]), "r", encoding="utf-8") as f:
                p["md"] = f.read()
        except OSError:
            p["md"] = ""
        p["text"] = p["md"]
        p["storage"] = md_to_storage(p["md"]) + extra.get(p["id"], "")
    return pages


def create_app(root: str = DEFAULT_ROOT, token: str = "", base_path: str = "/wiki") -> Flask:
    app = Flask(__name__)
    pages = _load(root)
    by_id = {p["id"]: p for p in pages}
    spaces = sorted({p.get("space", "") for p in pages})

    @app.before_request
    def _auth():
        if not token or request.path == "/__health":
            return None
        got = request.headers.get("Authorization", "")
        if got == "Bearer " + token:
            return None
        return jsonify({"statusCode": 401, "message": "Unauthorized; scope does not match"}), 401

    def _page_json(p: dict, with_body: bool) -> dict:
        item = {
            "id": p["id"],
            "type": "page",
            "status": "current",
            "title": p["title"],
            "space": {"key": p.get("space", ""), "name": p.get("space", "")},
            "version": {"number": 1, "when": p.get("updated", "") + "T10:00:00.000Z"},
            "history": {"lastUpdated": {"when": p.get("updated", "") + "T10:00:00.000Z"}},
            "ancestors": [{"title": p.get("breadcrumb", "").split(" › ")[0]}],
            "_links": {"webui": "/spaces/%s/pages/%s/%s" % (p.get("space", ""), p["id"], p["id"])},
        }
        if with_body:
            item["body"] = {"storage": {"value": p["storage"], "representation": "storage"}}
        return item

    @app.get(base_path + "/rest/api/content/search")
    def content_search():
        try:
            clauses = parse_cql(request.args.get("cql", ""))
        except CqlError as exc:
            return jsonify({"statusCode": 400, "message": str(exc)}), 400
        hits = [p for p in pages if match_cql(p, p["text"], clauses)]
        # 真 Confluence 按相关度排；这里用覆盖比例当分数，别让 limit 把对的页切掉
        text_clause = clauses.get("text")
        if text_clause:
            hits.sort(key=lambda p: _match_ratio(str(text_clause[1]), p["text"]), reverse=True)
        else:
            hits.sort(key=lambda p: p.get("updated", ""), reverse=True)
        start = int(request.args.get("start") or 0)
        limit = int(request.args.get("limit") or 25)
        limit = max(1, min(limit, 100))
        chunk = hits[start:start + limit]
        body = {"results": [_page_json(p, True) for p in chunk],
                "start": start, "limit": limit, "size": len(chunk), "_links": {}}
        if start + limit < len(hits):
            body["_links"]["next"] = "%s/rest/api/content/search?start=%d&limit=%d" % (
                base_path, start + limit, limit)
        return jsonify(body)

    @app.get(base_path + "/rest/api/content/<pid>")
    def content_get(pid):
        p = by_id.get(pid)
        if not p:
            return jsonify({"statusCode": 404, "message": "No content found with id: %s" % pid}), 404
        expand = request.args.get("expand", "")
        return jsonify(_page_json(p, "body.storage" in expand or not expand))

    @app.get(base_path + "/rest/api/space")
    def space_list():
        limit = int(request.args.get("limit") or 25)
        items = [{"key": k, "name": k, "type": "global"} for k in spaces[:limit]]
        return jsonify({"results": items, "size": len(items), "limit": limit})

    @app.get("/__health")
    def __health():
        return jsonify({"ok": True, "pages": len(pages), "spaces": spaces})

    return app


def main():
    ap = argparse.ArgumentParser(description="本地 Confluence 兼容 mock")
    ap.add_argument("--root", default=DEFAULT_ROOT)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--token", default="devtoken")
    ap.add_argument("--base-path", default="/wiki")
    args = ap.parse_args()
    app = create_app(args.root, args.token, args.base_path)
    print("Confluence mock: http://%s:%d%s  token=%s" % (args.host, args.port, args.base_path, args.token))
    app.run(host=args.host, port=args.port, debug=False)


if __name__ == "__main__":
    main()
