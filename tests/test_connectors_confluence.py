"""Confluence（内网、账号密码）连接器：客户端参数、探测、检索、正文。

没有内网实例可打，所以把 atlassian 客户端换成假的：验的是我们自己那层的映射
（配置 → 客户端参数、页面/空间 → Ref、storage HTML → 纯文本、异常 → 机器码）。
"""
from __future__ import annotations

import pytest

from autoloop import connectors as c


def _cf():
    """连接器已经是插件：改内部函数得按插件模块改。"""
    return c.plugins()["confluence"].module

SPACES = [{"key": "DEV", "name": "研发", "type": "global", "status": "current"},
          {"key": "OPS", "name": "运维", "type": "global", "status": "current"}]
PAGES = [{"id": "101", "title": "接入规范", "space": {"key": "DEV"},
          "version": {"number": 3, "when": "2026-12-20T10:00:00.000+08:00"}},
         {"id": "102", "title": "发布流程", "space": {"key": "DEV"},
          "version": {"number": 7, "when": "2026-12-19T10:00:00.000+08:00"}}]
PAGE_BODY = ("<h1>接入规范</h1><p>先申请 <b>只读</b> 账号。</p>"
             "<ul><li>第一步</li><li>第二步</li></ul>")


class FakeConfluence:
    """只实现我们用到的那几个方法，形状按 Server REST v1 的返回。"""

    def __init__(self, spaces=None, pages=None, body=None, fail=None):
        self.spaces = SPACES if spaces is None else spaces
        self.pages = PAGES if pages is None else pages
        self.body = PAGE_BODY if body is None else body
        self.fail = fail or {}
        self.calls = []

    def get_all_spaces(self, limit=25):
        self.calls.append(("get_all_spaces", limit))
        self._maybe_fail("get_all_spaces")
        return {"results": self.spaces[:limit], "size": len(self.spaces)}

    def get_space(self, key, **kw):
        self.calls.append(("get_space", key))
        self._maybe_fail("get_space")
        hit = next((s for s in self.spaces if s["key"] == key), None)
        if not hit:
            raise RuntimeError("HTTP 404 Not Found")
        return hit

    def cql(self, cql, start=0, limit=None, expand=None, **kw):
        self.calls.append(("cql", cql, limit))
        self._maybe_fail("cql")
        rows = [p for p in self.pages if p["title"] in cql or "type=page" in cql]
        if 'space="' in cql:
            key = cql.split('space="')[1].split('"')[0]
            rows = [p for p in rows if (p.get("space") or {}).get("key") == key]
        if "title = " in cql:
            title = cql.split('title = "')[1].split('"')[0]
            rows = [p for p in rows if p["title"] == title]
        if "title ~ " in cql:
            word = cql.split('title ~ "')[1].split('"')[0]
            rows = [p for p in rows if word in p["title"]]
        rows = rows[: (limit or 25)]
        return {"results": rows, "size": len(rows), "totalSize": len(rows)}

    def get_all_pages_from_space(self, space_key, **kw):
        self.calls.append(("get_all_pages_from_space", space_key, kw.get("limit")))
        self._maybe_fail("get_all_pages_from_space")
        limit = kw.get("limit") or 25
        return iter([p for p in self.pages if (p.get("space") or {}).get("key") == space_key][:limit])

    def get_page_by_id(self, page_id, expand=None, **kw):
        self.calls.append(("get_page_by_id", page_id, expand))
        self._maybe_fail("get_page_by_id")
        hit = next((p for p in self.pages if p["id"] == str(page_id)), None)
        if not hit:
            raise RuntimeError("HTTP 404 Not Found")
        out = dict(hit)
        if expand and "body.storage" in expand:
            out["body"] = {"storage": {"value": self.body}}
            out["version"] = dict(hit["version"], by={"displayName": "张三"})
        return out

    def _maybe_fail(self, name):
        exc = self.fail.get(name)
        if exc:
            raise exc


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path))
    c.clear_cache()
    return tmp_path


def _save(**kw):
    payload = {"name": "内网 Wiki", "type": "confluence",
               "baseUrl": "https://wiki.corp.example.com", "defaultRepo": "DEV",
               "user": "zhangsan", "token": "p@ss"}
    payload.update(kw)
    return c.save_connector(payload)


def test_client_uses_configured_url_and_password(home, monkeypatch):
    seen = {}

    class Ctor:
        def __init__(self, **kwargs):
            seen.update(kwargs)

    monkeypatch.setattr("atlassian.Confluence", Ctor)
    cf = _cf()
    item = _save()
    cfg = c.get_connector(item["id"], with_secret=True)
    secret = cfg.pop("_secret")
    cf._client(c.PluginCtx(cfg, secret))
    assert seen["url"] == "https://wiki.corp.example.com"
    assert seen["username"] == "zhangsan"
    assert seen["password"] == "p@ss"
    assert seen["cloud"] is False          # 内网走 Server/DC 的 REST v1
    # 用户名落在配置里，密码只在 secret.json，列表接口不外泄
    assert item["user"] == "zhangsan"
    assert "p@ss" not in str(c.list_connectors())


def test_missing_credentials_says_what_to_fill(home):
    item = _save(token="")
    with pytest.raises(c.ConnectorError) as err:
        c.search_objects(item["id"], "s", "", 5)
    assert err.value.code == "connector_need_credential"

    steps = c.probe_connector(item["id"])["steps"]
    assert steps[0]["ok"] is False and steps[1]["ok"] is None


def test_probe_search_resolve_detail(home, monkeypatch):
    fake = FakeConfluence()
    monkeypatch.setattr(_cf(), "_client", lambda ctx: fake)
    item = _save()

    steps = c.probe_connector(item["id"])["steps"]
    by = {s["key"]: s for s in steps}
    assert by["cred"]["ok"] is True and "zhangsan" in by["cred"]["detail"]
    assert by["auth"]["ok"] is True and "2 个空间" in by["auth"]["detail"]
    # 探测把可见空间回给界面，默认空间可以点着选，不用记 key
    assert [o["key"] for o in by["auth"]["options"]] == ["DEV", "OPS"]
    assert by["auth"]["options"][0]["label"] == "研发"
    assert by["space"]["ok"] is True and "DEV" in by["space"]["detail"]
    assert by["object"]["ok"] is True and "页面" in by["object"]["label"]

    # 不带关键词：直接列空间里的页面
    pages = c.search_objects(item["id"], "p", "", 10)
    assert [r["key"] for r in pages] == ["101", "102"]
    assert pages[0]["label"] == "接入规范"
    assert pages[0]["desc"].startswith("DEV · v3")
    assert pages[0]["url"] == "https://wiki.corp.example.com/pages/viewpage.action?pageId=101"
    assert pages[0]["params"]["pageId"] == "101"

    # 关键词走 CQL，标题模糊匹配
    hit = c.search_objects(item["id"], "p", "发布", 10)
    assert [r["key"] for r in hit] == ["102"]

    spaces = c.search_objects(item["id"], "s", "运维", 10)
    assert [r["key"] for r in spaces] == ["OPS"]
    assert spaces[0]["url"].endswith("/display/OPS")

    by_id = c.resolve_ref(f"{item['id']}:p:101")
    assert by_id["label"] == "接入规范"
    by_title = c.resolve_ref(f"{item['id']}:p:DEV/发布流程")
    assert by_title["key"] == "102"
    space = c.resolve_ref(f"{item['id']}:s:DEV")
    assert space["label"] == "研发"

    det = c.detail_ref(f"{item['id']}:p:101")
    assert "接入规范" in det["body"]
    assert "第一歩" not in det["body"] and "第一步" in det["body"]
    assert "<p>" not in det["body"] and "<b>" not in det["body"]
    assert "v3" in det["state"] and "张三" in det["state"]


def test_http_errors_map_to_actionable_codes(home, monkeypatch):
    class Resp:
        status_code = 401

    class Boom(RuntimeError):
        response = Resp()

    fake = FakeConfluence(fail={"get_all_spaces": Boom("401 Unauthorized")})
    monkeypatch.setattr(_cf(), "_client", lambda ctx: fake)
    item = _save()
    steps = c.probe_connector(item["id"])["steps"]
    by = {s["key"]: s for s in steps}
    assert by["auth"]["ok"] is False
    assert "认证失败" in by["auth"]["detail"]


def test_missing_page_and_empty_space(home, monkeypatch):
    fake = FakeConfluence()
    monkeypatch.setattr(_cf(), "_client", lambda ctx: fake)
    item = _save()

    with pytest.raises(c.ConnectorError) as err:
        c.resolve_ref(f"{item['id']}:p:999")
    assert err.value.code == "connector_not_found"

    no_space = c.save_connector({"name": "无空间", "type": "confluence",
                                 "baseUrl": "https://wiki.corp.example.com",
                                 "user": "u", "token": "p"})
    with pytest.raises(c.ConnectorError) as err:
        c.search_objects(no_space["id"], "p", "", 5)
    assert err.value.code == "connector_need_repo"


def test_long_body_is_truncated(home, monkeypatch):
    fake = FakeConfluence(body="<p>" + "很长的一段话。" * 2000 + "</p>")
    monkeypatch.setattr(_cf(), "_client", lambda ctx: fake)
    item = _save()
    det = c.detail_ref(f"{item['id']}:p:101")
    assert len(det["body"]) <= _cf().TEXT_LIMIT + 30
    assert det["body"].endswith("已截断）")


def test_ref_with_and_without_space(home, monkeypatch):
    """@wiki:p:101 走默认空间；@wiki:s:OPS:p:201 显式指定空间。"""
    ops_page = {"id": "201", "title": "运维手册", "space": {"key": "OPS"},
                "version": {"number": 1, "when": "2026-12-01T10:00:00.000+08:00"}}
    fake = FakeConfluence(pages=PAGES + [ops_page])
    monkeypatch.setattr(_cf(), "_client", lambda ctx: fake)
    cid = _save()["id"]                       # 默认空间 DEV

    assert c.resolve_ref(f"{cid}:p:101")["label"] == "接入规范"
    assert c.resolve_ref(f"{cid}:s:DEV:p:102")["label"] == "发布流程"
    # 标题三种写法：空间/标题、空间:p:标题、只写标题（落默认空间）
    assert c.resolve_ref(f"{cid}:p:DEV/发布流程")["key"] == "102"
    assert c.resolve_ref(f"{cid}:s:DEV:p:发布流程")["key"] == "102"
    assert c.resolve_ref(f"{cid}:p:发布流程")["key"] == "102"

    # 页面不在默认空间：说清楚它在哪个空间，并给出能用的写法
    with pytest.raises(c.ConnectorError) as err:
        c.resolve_ref(f"{cid}:p:201")
    assert err.value.code == "connector_not_found"
    assert "OPS" in err.value.message and f"@{cid}:s:OPS:p:201" in err.value.hint

    obj = c.resolve_ref(f"{cid}:s:OPS:p:201")
    assert obj["label"] == "运维手册"
    # 跨空间的页面引用自带空间，之后换默认空间也还取得回来
    assert obj["ref"] == f"{cid}:s:OPS:p:201"
    assert c.detail_ref(f"{cid}:s:OPS:p:201")["body"].startswith("接入规范")

    # 纯空间引用不只带冒号时照旧是空间
    assert c.resolve_ref(f"{cid}:s:OPS")["label"] == "运维"

    # 句末标点不算 key
    assert c.find_refs(f"看下 @{cid}:s:DEV:p:102。") == [f"{cid}:s:DEV:p:102"]


def test_detail_returns_renderable_html(home, monkeypatch):
    """会话里的页面卡按 bodyHtml 渲染，样式接近 Confluence 里打开的样子。"""
    body = ('<h1>接入规范</h1><p>先申请 <strong>只读</strong> 账号。</p>'
            '<ul><li>第一步</li></ul>'
            '<table><tbody><tr><th>项</th><th>值</th></tr><tr><td>a</td><td>b</td></tr></tbody></table>'
            '<ac:structured-macro ac:name="info"><ac:rich-text-body>'
            '<p>宏参数别当正文</p></ac:rich-text-body></ac:structured-macro>'
            '<ac:image><ri:attachment ri:filename="flow.png" /></ac:image>'
            '<p><a href="https://wiki.corp.example.com/x">链接</a></p>')
    monkeypatch.setattr(_cf(), "_client", lambda ctx: FakeConfluence(body=body))
    item = _save()

    det = c.detail_ref(f"{item['id']}:p:101")
    html = det["bodyHtml"]
    assert det["format"] == "confluence-storage" and det["space"] == "DEV"
    assert "<h1>接入规范</h1>" in html
    assert "<strong>只读</strong>" in html and "<li>第一步</li>" in html
    assert "<table>" in html and "<th>项</th>" in html
    assert 'href="https://wiki.corp.example.com/x"' in html and 'target="_blank"' in html
    assert "宏参数别当正文" not in html          # 宏内容不渲染成正文
    assert "［附件：flow.png］" in html
    assert "ac:" not in html and "ri:" not in html
    # 纯文本那一路还在，给 Agent 提示词用
    assert "<" not in det["body"] and "接入规范" in det["body"]


def test_search_by_page_id_hits_get_page_by_id(home, monkeypatch):
    """菜单里输页面 id 时要按 id 查：标题检索搜不到纯数字。"""
    fake = FakeConfluence()
    monkeypatch.setattr(_cf(), "_client", lambda ctx: fake)
    item = _save(defaultRepo="")
    rows = c.search_objects(item["id"], "p", "102", 5)
    assert [r["key"] for r in rows] == ["102"]
    assert fake.calls[-1][0] == "get_page_by_id"


def test_search_hint_says_where_it_looked(home, monkeypatch):
    """搜不到时要说清「只在默认空间里搜」——不然人以为连接器坏了。"""
    fake = FakeConfluence()
    monkeypatch.setattr(_cf(), "_client", lambda ctx: fake)
    item = _save()
    assert c.search_objects(item["id"], "p", "zzz", 5) == []
    hint = c.search_hint(item["id"], "p", "zzz")
    assert "DEV" in hint and "别的空间" in hint

    # 没设默认空间：说清数字 id 只能直接写引用
    bare = _save(name="没默认空间", defaultRepo="")
    assert "默认空间" in c.search_hint(bare["id"], "p", "")


def test_search_hint_falls_back_to_config(home):
    """插件没写 explain 的那种：至少把「没填地址 / 没填口令」指出来。"""
    item = c.save_connector({"name": "空址", "type": "confluence",
                             "user": "u", "token": "p"})
    assert "地址" in c.search_hint(item["id"], "p", "x")
    no_pwd = c.save_connector({"name": "空口令", "type": "confluence",
                               "baseUrl": "https://w.example.com", "user": "u"})
    assert "口令" in c.search_hint(no_pwd["id"], "p", "x")


def test_outline_gives_headings_not_full_text(home, monkeypatch):
    """outline 只回标题层级和字数：几十个字就够判断要不要读全文。"""
    body = ("<h1>接入规范</h1><p>" + "废话" * 500 + "</p>"
            "<h2>申请账号</h2><p>填表</p><h2>联调</h2>")
    monkeypatch.setattr(_cf(), "_client", lambda ctx: FakeConfluence(body=body))
    item = _save()
    out = c.outline_ref(f"{item['id']}:p:101")
    assert out["lines"][0] == "接入规范"
    assert "· 申请账号" in out["lines"] and "· 联调" in out["lines"]
    assert out["chars"] > 1000
    assert len("\n".join(out["lines"])) < 200        # 大纲本身很小


def test_context_lines_in_outline_mode_stays_small(home, monkeypatch):
    """mode=outline：进上下文的是大纲，不是正文。"""
    (home / "config.json").write_text('{"connectorCtx": {"mode": "outline"}}',
                                      encoding="utf-8")
    body = "<h1>接入规范</h1><p>" + "正文内容" * 300 + "</p><h2>联调</h2>"
    monkeypatch.setattr(_cf(), "_client", lambda ctx: FakeConfluence(body=body))
    item = _save()
    joined = "\n".join(c.context_lines("看 @%s:p:101 讲了啥" % item["id"]))
    assert "大纲：接入规范" in joined
    assert "正文内容正文内容" not in joined
    # 大纲 + 一行 skill 指针（这个连接器没配 skill）；仍然远小于一页正文
    assert len(joined) < 650
