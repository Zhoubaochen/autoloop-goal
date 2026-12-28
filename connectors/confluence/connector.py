"""内网 Confluence（数据中心版）：页面 / 空间。

站点地址 + 账号 + 密码（基本认证），读走 atlassian-python-api 的 Confluence 类
（cloud=False 即 Server/DC 的 REST v1）。地址一律来自连接器配置。

引用写法：
    @wiki:p:123456            默认空间里的这一页
    @wiki:s:DEV:p:123456      指定空间里的这一页
    @wiki:s:DEV               空间本身
    @wiki:p:发布流程           按标题找（默认空间）

默认空间是必填项：页面只在空间里搜。没填空间就只剩「全站按标题搜」，
Confluence 的 CQL 对中文标题按词切分，经常搜不到；而且全站搜慢、容易撞无关页面。
所以保存连接器时就拦住，不让人带着半配的连接器去用。
"""

import html as _html
import re
import time
from html.parser import HTMLParser

TYPE = {
    "label": "Confluence",
    "host": "",
    "baseUrl": "https://wiki.example.com",
    "auth": "password",
    # 同目录的 SKILL.md：@ 到页面时，这本手册连同凭据环境变量一起交给 Agent
    # （连接器只读，改正文/加评论靠手册里的 curl）
    "skill": "confluence",
    "tokenHint": "内网 Confluence 用账号密码（不是 API Token）；建议给只读账号",
    "kinds": [
        {"id": "p", "label": "页面"},
        {"id": "s", "label": "空间"},
    ],
    "fields": {
        "baseUrl": {"label": "站点地址", "placeholder": "https://wiki.corp.example.com"},
        # 空间必填：见文件头。requiredHint 会在保存失败时原样显示给人看。
        "defaultRepo": {"label": "默认空间", "placeholder": "SPACE（例 DEV）",
                        "required": True,
                        "requiredHint": "页面只在空间里搜；不填就只能全站搜，中文标题容易搜不到，"
                                        "@ 菜单也列不出页面。填一个空间 key，例如 DEV"},
        "user": {"label": "用户名", "placeholder": "域账号，例如 zhangsan"},
        "token": {"label": "密码", "placeholder": "留空表示不改"},
    },
}

TEXT_LIMIT = 4000    # 正文截断，别把提示词撑爆
HTML_LIMIT = 20000


def _client(ctx):
    try:
        from atlassian import Confluence
    except ImportError as exc:  # noqa: BLE001
        raise ctx.error("connector_dependency", "没装 atlassian-python-api",
                        "pip install atlassian-python-api（或 pip install -r requirements.txt）",
                        500) from exc
    pwd = ctx.token
    if not ctx.user or not pwd:
        raise ctx.error("connector_need_credential", "Confluence 要用户名和密码",
                        "填内网账号和密码（不是 API Token），建议给只读账号")
    return Confluence(url=ctx.base_url(), username=ctx.user, password=pwd,
                      cloud=False, timeout=ctx.timeout)


def _guard(ctx, fn, *args, **kwargs):
    """把库里的 HTTP / 连接异常翻成连接器自己的机器码，界面才知道下一步说什么。"""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - 库的异常类型不统一
        if type(exc).__name__ == "ConnectorError":
            raise
        status = getattr(getattr(exc, "response", None), "status_code", None)
        text = f"{type(exc).__name__}: {exc}"[:300]
        if status is None:
            # 有的分支只把状态码写进消息里（例如 RuntimeError("HTTP 404 Not Found")）
            hit = re.search(r"\b(401|403|404)\b", text)
            status = int(hit.group(1)) if hit else None
        if status in (401, 403):
            raise ctx.error("connector_auth", f"认证失败（HTTP {status}）",
                            "用户名或密码不对，或账号没有读权限", 401) from exc
        if status == 404:
            raise ctx.error("connector_not_found", "地址或对象不存在（HTTP 404）",
                            "站点地址别带 /rest/api；空间 key 和数据中心版一致吗", 404) from exc
        if status:
            raise ctx.error("connector_http", f"HTTP {status}：{text}",
                            "看一眼站点地址和服务状态", 502) from exc
        raise ctx.error("connector_unreachable", f"连不上：{text}",
                        "检查内网地址、证书（自签名要换证书或信任）和代理", 502) from exc


def _rows(data):
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if isinstance(data, dict):
        for key in ("results", "spaces", "content", "items"):
            rows = data.get(key)
            if isinstance(rows, list):
                return [r for r in rows if isinstance(r, dict)]
        if data.get("id") or data.get("key"):
            return [data]
    return []


def _take(gen, n):
    out = []
    for row in gen or []:
        if isinstance(row, dict):
            out.append(row)
        if len(out) >= n:
            break
    return out


_SPACE_PAGE = re.compile(r"^([^:/\s]+):p:(.+)$")


def _parse_page(ctx, key):
    """页面 key 拆成（空间, 页面）。四种写法都认：

    `123456`、`DEV:p:123456`、`DEV/发布流程`、`发布流程`；
    没写空间就用连接器的默认空间。
    """
    raw = str(key or "").strip()
    default = ctx.default_repo
    m = _SPACE_PAGE.match(raw)
    if m:
        return m.group(1), m.group(2).strip()
    if "/" in raw:
        head, _, tail = raw.partition("/")
        if head.strip() and tail.strip():
            return head.strip(), tail.strip()
    return default, raw


def _page_ref(ctx, row, space=""):
    pid = str(row.get("id") or "")
    title = str(row.get("title") or "")
    sp = str((row.get("space") or {}).get("key") or space or ctx.default_repo or "")
    default = ctx.default_repo
    ver = (row.get("version") or {})
    author = str((ver.get("by") or {}).get("displayName")
                 or (row.get("history") or {}).get("lastUpdated", {})
                 .get("by", {}).get("displayName") or "")
    # 2026-12-20T10:00:00.000+08:00 → 2026-12-20 10:00，卡片上就这一行能看
    when = str(ver.get("when") or "")
    modified = when[:16].replace("T", " ") if when else ""
    desc = " · ".join(x for x in [
        sp,
        f"v{ver.get('number')}" if ver.get("number") else "",
        modified[:10]] if x)
    # 页面不在默认空间时把空间写进引用（@wiki:s:OPS:p:101），否则换个默认空间就取不到了
    kind, key = ("p", pid) if (not sp or not default or sp == default) else ("s", f"{sp}:p:{pid}")
    return ctx.ref(kind, key, label=title or pid, desc=desc,
                   url=f"{ctx.base_url()}/pages/viewpage.action?pageId={pid}" if pid else "",
                   params={"space": sp, "pageId": pid, "title": title,
                           "author": author, "modified": modified,
                           "version": ver.get("number")})


def _space_ref(ctx, row):
    key = str(row.get("key") or "")
    return ctx.ref("s", key, label=str(row.get("name") or key),
                   desc=" · ".join(x for x in [str(row.get("type") or ""),
                                               str(row.get("status") or "")] if x),
                   url=f"{ctx.base_url()}/display/{key}" if key else "",
                   params={"space": key})


def _text(raw):
    """storage 格式的 HTML 转成能读的纯文本：留段落换行，去掉标签。"""
    text = re.sub(r"<br\s*/?>", "\n", str(raw or ""), flags=re.I)
    text = re.sub(r"</(p|div|li|h[1-6]|tr|table)>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = _html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# 会话里要把页面画得像 Confluence 里打开的样子，所以留一层白名单 HTML：
# 段落、标题、列表、表格、代码、引用、链接这些照原样渲染；宏、附件、图片只留占位，
# 别把 ac:/ri: 那些私有标签直接扔给浏览器。
_KEEP = {"p", "div", "span", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li",
         "strong", "b", "em", "i", "u", "s", "del", "code", "pre", "blockquote",
         "table", "thead", "tbody", "tfoot", "tr", "th", "td", "a", "sup", "sub",
         "dl", "dt", "dd"}
_VOID = {"br", "hr"}
_ATTRS = {"a": ("href",), "td": ("colspan", "rowspan"), "th": ("colspan", "rowspan")}


def _html_safe(raw):
    """Confluence storage → 能安全渲染的 HTML（够像页面里的样子就行）。"""

    class Reb(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.out = []
            self.stack = []
            self.skip = 0

        def handle_starttag(self, tag, attrs):
            t = tag.lower()
            d = {k.lower(): (v or "") for k, v in attrs}
            if t in ("ac:structured-macro", "ac:macro"):
                self.skip += 1
                return
            if self.skip:
                return
            if t == "ac:image":
                return                      # 图片本身交给里面的 ri:attachment / ri:url 说话
            if t == "ri:attachment":
                self.out.append('<span class="cf-ph">［附件：%s］</span>'
                                % _html.escape(d.get("ri:filename", "")))
                return
            if t == "ri:url":
                self.out.append('<span class="cf-ph">［图片］</span>')
                return
            if t == "ri:page":
                title = d.get("ri:content-title") or d.get("ri:page-title") or ""
                icon = ' class="cf-page"' if title else ""
                self.out.append('<span%s>［页面：%s］</span>' % (icon, _html.escape(title)))
                return
            if t in _VOID:
                self.out.append("<%s>" % t)
                return
            if t not in _KEEP:
                return
            keep = []
            for k in _ATTRS.get(t, ()):
                if d.get(k):
                    keep.append('%s="%s"' % (k, _html.escape(d[k], quote=True)))
            if t == "a" and d.get("href"):
                keep.append('href="%s" target="_blank" rel="noreferrer"'
                            % _html.escape(d["href"], quote=True))
            self.out.append("<%s%s>" % (t, (" " + " ".join(keep)) if keep else ""))
            self.stack.append(t)

        def handle_startendtag(self, tag, attrs):
            self.handle_starttag(tag, attrs)

        def handle_endtag(self, tag):
            t = tag.lower()
            if t in ("ac:structured-macro", "ac:macro"):
                self.skip = max(0, self.skip - 1)
                return
            if self.skip or t not in self.stack:
                return
            while self.stack:
                last = self.stack.pop()
                self.out.append("</%s>" % last)
                if last == t:
                    break

        def handle_data(self, data):
            if self.skip:
                return
            self.out.append(_html.escape(data))

    p = Reb()
    try:
        p.feed(str(raw or ""))
        p.close()
    except Exception:  # noqa: BLE001 - HTML 再脏也不该把整条消息拖挂
        return ""
    while p.stack:
        p.out.append("</%s>" % p.stack.pop())
    return "".join(p.out)[:HTML_LIMIT]


def _msg(exc):
    hint = getattr(exc, "hint", "")
    msg = getattr(exc, "message", str(exc))
    return msg + ("｜" + hint if hint else "")


def probe(ctx):
    steps = []

    def step(key, label, ok, detail, ms=0, options=None):
        one = {"key": key, "label": label, "ok": ok, "detail": detail, "ms": ms}
        if options:
            one["options"] = options
        steps.append(one)

    try:
        cl = _client(ctx)
    except Exception as exc:  # noqa: BLE001
        step("cred", "账号密码", False, _msg(exc))
        step("auth", "认证", None, "未执行")
        step("space", "空间", None, "未执行")
        step("object", "页面", None, "未执行")
        return steps
    step("cred", "账号密码", True, f"{ctx.user}（密码已保存）")

    t0 = time.time()
    try:
        spaces = _rows(_guard(ctx, cl.get_all_spaces, limit=25))
        sample = f"，样例：{spaces[0].get('key')}" if spaces else ""
        # 顺手把可见空间回给界面，点一下就能填成默认空间，不用记 key
        opts = [{"key": str(s.get("key") or ""), "label": str(s.get("name") or "")}
                for s in spaces if s.get("key")][:8]
        step("auth", "认证", True, f"已登录，可见 {len(spaces)} 个空间{sample}",
             int((time.time() - t0) * 1000), options=opts)
    except Exception as exc:  # noqa: BLE001
        step("auth", "认证", False, _msg(exc))
        step("space", "空间", None, "未执行")
        step("object", "页面", None, "未执行")
        return steps

    space = ctx.default_repo
    if not space:
        # 必填项没填：这里给 False 而不是 None，探测结果才能一眼看出「还差一步」，
        # 不然界面上是「未执行」，看着像探测没跑完
        step("space", "空间", False,
             "没填默认空间：页面只在空间里搜，不填就只能全站搜（慢且中文标题常搜不到）")
        step("object", "页面", None, "未执行")
        return steps
    t0 = time.time()
    try:
        info = _guard(ctx, cl.get_space, space)
        step("space", "空间", True, f"{space}（{info.get('name') or ''}）",
             int((time.time() - t0) * 1000))
    except Exception as exc:  # noqa: BLE001
        step("space", "空间", False, _msg(exc))
        step("object", "页面", None, "未执行")
        return steps

    t0 = time.time()
    try:
        found = _guard(ctx, cl.cql, f'space="{space}" and type=page', limit=3,
                       expand="space,version,version.by")
        rows = _rows(found)
        total = found.get("totalSize") if isinstance(found, dict) else None
        sample = f"，样例：{rows[0].get('title')}" if rows else ""
        step("object", "页面", True,
             f"读到 {total if total is not None else len(rows)} 个页面{sample}",
             int((time.time() - t0) * 1000))
    except Exception as exc:  # noqa: BLE001
        step("object", "页面", False, _msg(exc))
    return steps


def _fold(text) -> str:
    """标题比对用的归一化：去所有空白、转小写。

    中文标题里常见「接入 规范」这种夹空格写法，人搜「接入规范」不该搜不到。
    """
    return re.sub(r"\s+", "", str(text or "")).lower()


def title_hits(title, q) -> bool:
    """标题模糊匹配：按空格/逗号切开，每个词都要出现在标题里（顺序不限）。

    比 CQL 的 `title ~` 宽：CQL 是全文分词匹配，中文标题常被切成词，
    搜「发布流程」在「发布流程规范」里能中，但在「规范-发布流程」里就不一定。
    这里退回纯子串，宁可多给几条，也别让人以为「没有这个页面」。
    """
    t = _fold(title)
    parts = [p for p in re.split(r"[\s,，、]+", str(q or "")) if p]
    if not parts:
        return False
    return all(_fold(p) in t for p in parts)


def _space_pages(ctx, cl, space: str, limit: int):
    """按空间取页面清单。

    CQL 搜不到时靠这份清单在本地做子串匹配——所以取的量要比 limit 大得多，
    上限放在 500（再大的空间该用 CQL，本地扫全量会慢）。
    """
    return _rows(_guard(ctx, lambda: _take(cl.get_all_pages_from_space(
        space, limit=limit, expand="space,version,version.by"), limit)))


def search(ctx, kind, q, limit=20):
    cl = _client(ctx)
    qs = str(q or "").strip()
    if kind == "s":
        rows = _rows(_guard(ctx, cl.get_all_spaces, limit=max(limit * 2, 25)))
        out = []
        for r in rows:
            key = str(r.get("key") or "")
            name = str(r.get("name") or "")
            if qs and qs.lower() not in key.lower() and qs.lower() not in name.lower():
                continue
            out.append(_space_ref(ctx, r))
            if len(out) >= limit:
                break
        return out

    space = ctx.default_repo
    if qs.isdigit():
        # 很多人是直接从地址栏拿页面 id 来 @，标题检索搜不到纯数字，按 id 查一次更准
        try:
            row = _guard(ctx, cl.get_page_by_id, qs, expand="space,version,version.by")
        except Exception:  # noqa: BLE001 - 这个 id 不存在就继续按标题找
            row = None
        if row:
            return [_page_ref(ctx, row, space)]
    # 空间必填：不做全站搜。全站搜既慢（几百个空间一起扫）又容易撞到别的团队的同名页面，
    # 而且中文标题在 CQL 里按词切，命中率本来就差。
    if not space:
        raise ctx.error("connector_need_repo", "这个连接器还没填默认空间",
                        "到「系统参数 → 连接器」把默认空间填上（例如 DEV）："
                        "页面只在空间里搜，全站搜又慢又不准", 400)
    if qs:
        # 1) 先让 Confluence 按标题搜（快，能命中几千页的空间）
        cql = 'type=page and space="%s" and title ~ "%s"' % (space, qs.replace('"', ""))
        rows = _rows(_guard(ctx, cl.cql, cql, limit=limit, expand="space,version,version.by"))
        if rows:
            return [_page_ref(ctx, r, space) for r in rows][:limit]
        # 2) CQL 没中不要直接报「没有」：拉一份空间页面清单本地做子串匹配，
        #    中文标题、中间夹空格、词序不同的情况靠这一步兜住
        pages = _space_pages(ctx, cl, space, max(limit * 20, 200))
        hits = [r for r in pages if title_hits(r.get("title"), qs)]
        return [_page_ref(ctx, r, space) for r in hits][:limit]
    rows = _space_pages(ctx, cl, space, limit)
    return [_page_ref(ctx, r, space) for r in rows][:limit]


def explain(ctx, kind, q, error=None):
    """菜单搜不到时给一句人话，别让人对着「没有匹配的」瞎猜。"""
    if error is not None:
        return str(getattr(error, "message", "") or error)
    space = ctx.default_repo
    if kind == "s":
        return "空间列表是「这个账号能看到的全部空间」，搜不到说明账号没权限或名字不对"
    if not ctx.user or not ctx.token:
        return "这个连接器还没填账号密码，先去「系统参数 → 连接器」补上"
    if not space:
        return ("这个连接器还没填默认空间：页面只在空间里搜，去「系统参数 → 连接器」"
                "把空间填上再引用；知道页面 id 也可以直接写 "
                f"@{ctx.id}:p:页面id 或 @{ctx.id}:s:空间:p:页面id")
    return (f"只在默认空间 {space} 里按标题找：先把 Confluence 的标题搜一遍，没中再把"
            f"整个空间的页面标题拉下来做子串匹配。页面在别的空间就搜不到，"
            f"跨空间写 @{ctx.id}:s:其它空间:p:页面id；"
            f"也可能是这个账号没有 {space} 的读权限")


def resolve(ctx, kind, key):
    cl = _client(ctx)
    raw = str(key or "").strip()
    if not raw:
        raise ctx.error("connector_key_empty", "没给对象",
                        f"例如 @{ctx.id}:s:DEV、@{ctx.id}:p:123456、"
                        f"@{ctx.id}:s:DEV:p:123456")

    # 空间：@wiki:s:DEV；但 @wiki:s:DEV:p:123456 是「DEV 里的这一页」，
    # 引用里带空间就是为了指定页面在哪个空间
    if kind == "s" and not _SPACE_PAGE.match(raw):
        return _space_ref(ctx, _guard(ctx, cl.get_space, raw))

    space, page = _parse_page(ctx, raw)
    if page.isdigit():
        row = _guard(ctx, cl.get_page_by_id, page, expand="space,version,version.by") or {}
        got = str((row.get("space") or {}).get("key") or "")
        if space and got and got != space:
            raise ctx.error("connector_not_found",
                            f"页面 {page} 在空间 {got}，不在 {space}",
                            f"写成 @{ctx.id}:s:{got}:p:{page}，或改连接器的默认空间", 404)
        return _page_ref(ctx, row, space)

    # 不是 id：按标题找，空间限定在写明的空间或默认空间
    cql = 'type=page and title = "%s"' % page.replace('"', "")
    if space:
        cql += ' and space="%s"' % space
    rows = _rows(_guard(ctx, cl.cql, cql, limit=5, expand="space,version,version.by"))
    if not rows:
        where = f"空间 {space} 里" if space else "可见范围里"
        raise ctx.error("connector_not_found", f"没找到页面「{raw}」",
                        f"{where}没有这个标题；先在 @ 菜单里选页面，拿到 id 再引用", 404)
    return _page_ref(ctx, rows[0], space)


_HEAD = re.compile(r"<(h[1-6])[^>]*>(.*?)</\1>", re.I | re.S)


def outline(ctx, kind, key):
    """只给结构：标题层级 + 正文长度。几十个字就够判断要不要读全文。"""
    if kind == "s" and not _SPACE_PAGE.match(str(key or "").strip()):
        obj = resolve(ctx, "s", key)
        return {"lines": [f"空间 {obj['key']}「{obj['label']}」"], "chars": 0}
    cl = _client(ctx)
    obj = resolve(ctx, "p", key)
    pid = str((obj.get("params") or {}).get("pageId") or obj.get("key") or key)
    page = _guard(ctx, cl.get_page_by_id, pid,
                  expand="body.storage,space,version,version.by") or {}
    body_html = str(((page.get("body") or {}).get("storage") or {}).get("value") or "")
    heads = []
    for m in _HEAD.finditer(body_html):
        text = _text(m.group(2)).strip()
        if text:
            heads.append(("· " * (int(m.group(1)[1]) - 1)) + text[:60])
    text = _text(body_html)
    if not heads:
        heads = [text[:60] + ("…" if len(text) > 60 else "")] if text else ["（这页没正文）"]
    return {"lines": heads[:12], "chars": len(text), "title": str(page.get("title") or "")}


def detail(ctx, kind, key, with_comments=False):
    cl = _client(ctx)
    raw = str(key or "").strip()
    if kind == "s" and not _SPACE_PAGE.match(raw):
        obj = resolve(ctx, "s", key)
        body = f"空间 {obj['key']}：{obj['label']}（{obj['desc'] or '无描述'}）\n" \
               f"成员、页面清单请用 @ 菜单或 CLI 检索这个空间。"
        return {"ref": obj["ref"], "label": obj["label"], "url": obj["url"],
                "state": "", "labels": [], "body": body, "comments": []}

    # 页面：可能是 123、DEV:p:123、DEV/标题、标题，统一先解析成具体页面
    obj = resolve(ctx, "p", key)
    pid = str((obj.get("params") or {}).get("pageId") or obj.get("key") or raw)

    page = _guard(ctx, cl.get_page_by_id, pid,
                  expand="body.storage,space,version,version.by") or {}
    body_html = str(((page.get("body") or {}).get("storage") or {}).get("value") or "")
    text = _text(body_html)
    if len(text) > TEXT_LIMIT:
        text = text[:TEXT_LIMIT] + "…（正文过长，已截断）"
    ver = page.get("version") or {}
    head = " · ".join(x for x in [
        str((page.get("space") or {}).get("key") or ""),
        f"v{ver.get('number')}" if ver.get("number") else "",
        str(ver.get("when") or "")[:10],
        str((ver.get("by") or {}).get("displayName") or "")] if x)
    return {
        "ref": obj.get("ref") or f"{ctx.id}:p:{pid}",
        "label": str(page.get("title") or pid),
        "url": f"{ctx.base_url()}/pages/viewpage.action?pageId={pid}",
        "state": head,
        "labels": [str(x) for x in (page.get("metadata", {}).get("labels", {})
                                    .get("results", []) or []) if x],
        "body": text or "（这页没正文）",
        # 页面 HTML：给需要原样排版的调用方（会话只显示一行链接，不再渲染它）
        "bodyHtml": _html_safe(body_html),
        "format": "confluence-storage",
        "space": str((page.get("space") or {}).get("key") or ""),
        "comments": [],
    }


# ---------------------------------------------------------------- 读成表格（待办源用）

_TABLE = re.compile(r"<table[^>]*>(.*?)</table>", re.I | re.S)
_TR = re.compile(r"<tr[^>]*>(.*?)</tr>", re.I | re.S)
_TC = re.compile(r"<(td|th)\b([^>]*)>(.*?)</\1>", re.I | re.S)
_SPAN = re.compile(r'\b(colspan|rowspan)\s*=\s*["\']?(\d+)', re.I)
# Confluence 的日期元素：<time datetime="2026-12-23" />12月 23, 2026，显示文本是本地化的
_TIME_PAIR = re.compile(r"<time\b([^>]*)>.*?</time>", re.I | re.S)
_TIME_SELF = re.compile(r"<time\b([^>]*?)/>([^<]*)", re.I | re.S)
_DATETIME = re.compile(r'\bdatetime\s*=\s*["\']([^"\']+)["\']', re.I)
# 自闭合 time 后面吊着的显示文本：中文站「12月 23, 2026」、英文站「Dec 23, 2026」
_DATEY = re.compile(r"^\s*(?:\d{1,2}\s*月|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2}"
                    r"|\d{4}\s*[-/.]\s*\d{1,2})", re.I)


def _date_attr(attrs: str) -> str:
    m = _DATETIME.search(attrs or "")
    return m.group(1).strip() if m else ""


def _cell_text(inner: str) -> str:
    """单元格文本：日期元素取 datetime 机器值，别要「12月 23, 2026」这种人读格式。

    显示文本随站点语言变（英文站是 Dec 23, 2026），拿它没法解析，机器值才是可靠的。
    """
    html = str(inner or "")

    def _pair(m):
        return " " + (_date_attr(m.group(1)) or _text(m.group(0))) + " "

    def _self(m):
        dt = _date_attr(m.group(1))
        tail = m.group(2) or ""
        if not dt:
            return " " + tail
        # 机器值已经在手，后面吊着的那串人读日期就是重复，丢掉；其它文字留着
        return " " + dt + ("" if _DATEY.match(tail) else tail) + " "

    html = _TIME_PAIR.sub(_pair, html)
    html = _TIME_SELF.sub(_self, html)
    return _text(html).strip()


def _span(attrs: str, name: str) -> int:
    for k, v in _SPAN.findall(attrs or ""):
        if k.lower() == name:
            try:
                return max(1, min(int(v), 20))
            except ValueError:
                return 1
    return 1


def _grid(trs) -> list[list[str]]:
    """把 <tr> 摊成等宽的二维表：colspan/rowspan 按格子占位展开，避免整行错位。"""
    taken: set = set()
    cells: dict = {}
    width = 0
    for ri, tr in enumerate(trs):
        col = 0
        for m in _TC.finditer(tr):
            while (ri, col) in taken:
                col += 1
            attrs = m.group(2) or ""
            text = _cell_text(m.group(3))
            cs = _span(attrs, "colspan")
            rs = _span(attrs, "rowspan")
            for dr in range(rs):
                for dc in range(cs):
                    taken.add((ri + dr, col + dc))
                    cells[(ri + dr, col + dc)] = text
            col += cs
            width = max(width, col)
    out = []
    for ri in range(len(trs)):
        row = [cells.get((ri, c), "") for c in range(width)]
        if any(x.strip() for x in row):
            out.append(row)
    return out


def _tables(raw) -> list[list[list[str]]]:
    """正文里的所有表格，一张一个二维表（带表头行）。"""
    return [_grid(_TR.findall(m.group(1))) for m in _TABLE.finditer(str(raw or ""))]


def _split(grid) -> tuple[list[str], list[list[str]]]:
    """第一行当表头，其余当数据行；空表头补「列N」，保证每行列数一致。"""
    if not grid:
        return [], []
    width = max(len(r) for r in grid)
    head = []
    for i in range(width):
        name = (grid[0][i] if i < len(grid[0]) else "").strip()
        head.append(name or f"列{i + 1}")
    # 表头重名会让 cells 字典丢列，补个序号区分
    seen: dict = {}
    for i, h in enumerate(head):
        if h in seen:
            seen[h] += 1
            head[i] = f"{h}({seen[h]})"
        else:
            seen[h] = 1
    body = [[(r[i] if i < len(r) else "") for i in range(width)] for r in grid[1:]]
    return head, body


def _pick(tables, want: str):
    """选表：空=第一张，数字=第 N 张，其它=表头里包含这段字的表。返回 (grid, 错误说明)。"""
    tables = [t for t in tables if t]
    if not tables:
        return [], ""
    want = str(want or "").strip()
    if not want:
        return tables[0], ""
    if want.isdigit():
        i = int(want)
        if 1 <= i <= len(tables):
            return tables[i - 1], ""
        return [], f"这一页只有 {len(tables)} 张表，没有第 {i} 张"
    hit = [t for t in tables if want in " ".join(str(c) for c in t[0])]
    if hit:
        return hit[0], ""
    return [], f"没有表头含「{want}」的表"


def rows(ctx, kind, key, limit=200):
    """把页面里的表格读成 {columns, rows:[{id, cells}]}。

    object 可以写成 `123456`（第一张表）、`123456#2`（第二张表）、
    `123456#待办`（表头含「待办」的那张表）。返回值里带 `tables` 摘要，
    前端拿它提示「这一页有哪几张表」，免得选错。
    """
    want = max(1, min(int(limit or 200), 1000))
    raw_key = str(key or "").strip()
    if kind == "s" and not _SPACE_PAGE.match(raw_key):
        raise ctx.error("connector_kind_unsupported", "空间没有表格可读",
                        "待办源要选一个具体页面", 400)
    page_key, _, pick = raw_key.partition("#")
    page_key = page_key.strip() or raw_key
    cl = _client(ctx)
    obj = resolve(ctx, "p", page_key)
    pid = str((obj.get("params") or {}).get("pageId") or obj.get("key") or page_key)
    page = _guard(ctx, cl.get_page_by_id, pid,
                  expand="body.storage,space,version,version.by") or {}
    body_html = str(((page.get("body") or {}).get("storage") or {}).get("value") or "")
    tables = [t for t in _tables(body_html) if t]
    grid, err = _pick(tables, pick)
    if err:
        raise ctx.error("connector_table_missing", err,
                        "点「试读」看这一页有哪几张表，object 写成 页面ID#2 选第二张，"
                        "或 页面ID#待办 选表头含「待办」的那张", 400)
    head, body = _split(grid)
    out = []
    for i, line in enumerate(body[:want]):
        out.append({"id": f"{pid}-{i + 1}",
                    "cells": {head[j]: line[j] for j in range(len(head))}})
    digest = [{"index": i + 1, "head": [str(c) for c in t[0]][:6], "rows": max(0, len(t) - 1)}
              for i, t in enumerate(tables)]
    return {"columns": head, "rows": out, "tables": digest,
            "source": str(page.get("title") or pid)}
