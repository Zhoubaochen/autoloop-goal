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

    # 空间必填：不填当场拦在保存这一步，别让人带着半配的连接器去 @ 菜单里试
    with pytest.raises(c.ConnectorError) as err:
        c.save_connector({"name": "无空间", "type": "confluence",
                          "baseUrl": "https://wiki.corp.example.com",
                          "user": "u", "token": "p"})
    assert err.value.code == "connector_field_required"
    assert "默认空间" in err.value.message
    assert "空间" in err.value.hint

    # 老配置被手工改空（或历史遗留没空间）时，搜索也不许退化成全站搜
    cfg = c.get_connector(item["id"], with_secret=True)
    secret = cfg.pop("_secret")
    cfg["defaultRepo"] = ""
    with pytest.raises(c.ConnectorError) as err:
        _cf().search(c.PluginCtx(cfg, secret), "p", "接入", 5)
    assert err.value.code == "connector_need_repo"


def test_probe_flags_missing_space_as_failed(home, monkeypatch):
    """空间没填要给 ok=False（不是 None）：探测结论里「还差一步」要看得出来。"""
    fake = FakeConfluence()
    monkeypatch.setattr(_cf(), "_client", lambda ctx: fake)
    item = _save()
    cfg = c.get_connector(item["id"], with_secret=True)
    secret = cfg.pop("_secret")
    cfg["defaultRepo"] = ""
    steps = _cf().probe(c.PluginCtx(cfg, secret))
    by = {s["key"]: s for s in steps}
    assert by["space"]["ok"] is False
    assert "默认空间" in by["space"]["detail"]


def test_title_search_falls_back_to_substring(home, monkeypatch):
    """CQL 的 title ~ 对中文按词切，词序不同/夹空格常搜不到；要退到本地子串匹配。"""
    odd = {"id": "301", "title": "规范-发布流程", "space": {"key": "DEV"},
           "version": {"number": 2, "when": "2026-12-20T10:00:00.000+08:00"}}
    fake = FakeConfluence(pages=PAGES + [odd])
    monkeypatch.setattr(_cf(), "_client", lambda ctx: fake)
    item = _save()

    # 两个词分开写：CQL 里 "发布 流程" 不是原标题的子串（命中 0 条），
    # 本地按「每个词都出现」算，两条都该出来
    hit = c.search_objects(item["id"], "p", "发布 流程", 10)
    assert [r["key"] for r in hit] == ["102", "301"]
    # 连写但词序和标题相反：子串匹配也不该硬凑
    assert [r["key"] for r in c.search_objects(item["id"], "p", "流程发布", 10)] == []


def test_title_hits_ignores_spaces_and_case():
    cf = _cf()
    assert cf.title_hits("Access  Control", "access control") is True
    assert cf.title_hits("接入 规范 v2", "接入规范") is True
    assert cf.title_hits("发布流程", "发布 规范") is False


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
    """detail 仍然给页面 HTML（供外部调用方按原样排版；会话已不再渲染它）。"""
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
    item = _save()
    rows = c.search_objects(item["id"], "p", "102", 5)
    assert [r["key"] for r in rows] == ["102"]
    assert fake.calls[-1][0] == "get_page_by_id"

    # 按 id 是全局的：连接器没配空间也照样查得到（空间只约束「按标题搜」）
    cfg = c.get_connector(item["id"], with_secret=True)
    secret = cfg.pop("_secret")
    cfg["defaultRepo"] = ""
    rows = _cf().search(c.PluginCtx(cfg, secret), "p", "102", 5)
    assert [r["key"] for r in rows] == ["102"]


def test_search_hint_says_where_it_looked(home, monkeypatch):
    """搜不到时要说清「只在默认空间里搜」——不然人以为连接器坏了。"""
    fake = FakeConfluence()
    monkeypatch.setattr(_cf(), "_client", lambda ctx: fake)
    item = _save()
    assert c.search_objects(item["id"], "p", "zzz", 5) == []
    hint = c.search_hint(item["id"], "p", "zzz")
    assert "DEV" in hint and "别的空间" in hint

    # 没设默认空间（老配置）：说清页面只在空间里搜，并给直接写 id 的退路
    cfg = c.get_connector(item["id"], with_secret=True)
    secret = cfg.pop("_secret")
    cfg["defaultRepo"] = ""
    hint = _cf().explain(c.PluginCtx(cfg, secret), "p", "")
    assert "默认空间" in hint and ":p:" in hint


def test_search_hint_falls_back_to_config(home):
    """插件没写 explain 的那种：至少把「没填地址 / 没填口令」指出来。"""
    item = c.save_connector({"name": "空址", "type": "confluence",
                             "defaultRepo": "DEV",
                             "user": "u", "token": "p"})
    assert "地址" in c.search_hint(item["id"], "p", "x")
    no_pwd = c.save_connector({"name": "空口令", "type": "confluence",
                               "baseUrl": "https://w.example.com",
                               "defaultRepo": "DEV", "user": "u"})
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


def test_context_lines_gives_page_url_not_body(home, monkeypatch):
    """引用现场给的是页面链接：标题留一个认出对象用的，正文/大纲都不进上下文。"""
    body = "<h1>接入规范</h1><p>" + "正文内容" * 300 + "</p><h2>联调</h2>"
    monkeypatch.setattr(_cf(), "_client", lambda ctx: FakeConfluence(body=body))
    item = _save()
    joined = "\n".join(c.context_lines("看 @%s:p:101 讲了啥" % item["id"]))
    assert "「接入规范」" in joined
    assert "pageId=101" in joined                 # 点一下就到那一页
    assert "正文内容正文内容" not in joined         # 正文没进上下文
    assert "大纲：" not in joined
    assert len(joined) < 650


# ---------------------------------------------------------------- rows()：当待办源读表

TABLE_PAGE = """<h1>本周待办</h1>
<table><tbody>
<tr><th>事项</th><th>负责人</th><th>截止</th><th>状态</th></tr>
<tr><td>交周报</td><td>我</td><td><time datetime="2026-12-23" />12月 23, 2026</td><td>未开始</td></tr>
<tr><td>核对数据</td><td>小王</td><td><time datetime="2026-12-24" />12月 24, 2026</td><td>已完成</td></tr>
</tbody></table>"""

COLSPAN_PAGE = """<table><tbody>
<tr><th>事项</th><th colspan="2">时间</th><th>状态</th></tr>
<tr><td>交周报</td><td>12-23</td><td>15:00</td><td>未开始</td></tr>
</tbody></table>"""

ROWSPAN_PAGE = """<table><tbody>
<tr><th>事项</th><th>负责人</th></tr>
<tr><td rowspan="2">整理纪要</td><td>我</td></tr>
<tr><td>小王</td></tr>
</tbody></table>"""

TWO_TABLES_PAGE = """<table><tbody><tr><th>说明</th></tr>
<tr><td>本页由模板生成，别改</td></tr></tbody></table>
<table><tbody><tr><th>事项</th><th>截止</th></tr>
<tr><td>交周报</td><td>2026-12-23</td></tr></tbody></table>"""


def _rows(home, monkeypatch, body, key="101", limit=200):
    monkeypatch.setattr(_cf(), "_client", lambda ctx: FakeConfluence(body=body))
    item = _save()
    return c.plugin_call(item["id"], "rows", "p", key, limit)


def test_rows_reads_table_with_header_and_cells(home, monkeypatch):
    out = _rows(home, monkeypatch, TABLE_PAGE)
    assert out["columns"] == ["事项", "负责人", "截止", "状态"]
    assert len(out["rows"]) == 2
    first = out["rows"][0]
    assert first["cells"]["事项"] == "交周报"
    assert first["id"] == "101-1"                 # 行 id 稳定，同步时靠它认同一条


def test_rows_takes_datetime_attr_not_localized_text(home, monkeypatch):
    """Confluence 日期元素显示的是「12月 23, 2026」，机器值才解析得出来。"""
    out = _rows(home, monkeypatch, TABLE_PAGE)
    assert out["rows"][0]["cells"]["截止"] == "2026-12-23"
    assert "12月" not in out["rows"][0]["cells"]["截止"]


def test_rows_expands_colspan_so_columns_line_up(home, monkeypatch):
    """表头有合并单元格时不能整行右移，否则列映射全错。"""
    out = _rows(home, monkeypatch, COLSPAN_PAGE)
    assert out["columns"] == ["事项", "时间", "时间(2)", "状态"]
    cells = out["rows"][0]["cells"]
    assert cells["事项"] == "交周报"
    assert cells["状态"] == "未开始"               # 错位的话这里会是 15:00


def test_rows_expands_rowspan_downward(home, monkeypatch):
    out = _rows(home, monkeypatch, ROWSPAN_PAGE)
    assert [r["cells"]["负责人"] for r in out["rows"]] == ["我", "小王"]
    assert [r["cells"]["事项"] for r in out["rows"]] == ["整理纪要", "整理纪要"]


def test_rows_can_pick_table_by_index(home, monkeypatch):
    """第一张是说明表时，写 #2 就能抓到真正那张。"""
    assert _rows(home, monkeypatch, TWO_TABLES_PAGE)["columns"] == ["说明"]
    out = _rows(home, monkeypatch, TWO_TABLES_PAGE, key="101#2")
    assert out["columns"] == ["事项", "截止"]
    assert out["rows"][0]["cells"]["事项"] == "交周报"


def test_rows_can_pick_table_by_header_keyword(home, monkeypatch):
    out = _rows(home, monkeypatch, TWO_TABLES_PAGE, key="101#截止")
    assert out["columns"] == ["事项", "截止"]


def test_rows_lists_tables_so_the_ui_can_explain(home, monkeypatch):
    out = _rows(home, monkeypatch, TWO_TABLES_PAGE)
    assert [t["index"] for t in out["tables"]] == [1, 2]
    assert out["tables"][1]["head"][:2] == ["事项", "截止"]
    assert out["tables"][1]["rows"] == 1


def test_rows_bad_table_pick_says_how_to_fix(home, monkeypatch):
    monkeypatch.setattr(_cf(), "_client", lambda ctx: FakeConfluence(body=TWO_TABLES_PAGE))
    item = _save()
    with pytest.raises(c.ConnectorError) as ei:
        c.plugin_call(item["id"], "rows", "p", "101#9", 200)
    assert ei.value.code == "connector_table_missing"
    assert "2 张表" in ei.value.message
    assert "#2" in ei.value.hint
