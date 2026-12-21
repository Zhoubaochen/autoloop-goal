"""CNB 与 WPS 云文档连接器：地址可配（内网）、探测、检索、取正文。

两个系统都没有公开的测试实例，所以拿本地假服务顶：形状按 OpenAPI / AirScript
的真实返回造，专门盯「地址是不是完全来自配置」和「脚本结果有没有解对」。
"""
from __future__ import annotations

import json
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from autoloop import connectors as c

REPO = {"path": "corp/demo", "name": "demo", "private": True, "description": "内部工程"}
ISSUES = [
    {"number": 1, "title": "接口报 500", "state": "open", "body": "调 sync_task 一直 500",
     "author": {"username": "zhou"}, "labels": [{"name": "bug"}],
     "updated_at": "2026-12-20T10:00:00+08:00"},
    {"number": 2, "title": "加个目录树", "state": "closed", "body": "希望看到 diff",
     "author": {"username": "li"}, "labels": []},
]
PULLS = [
    {"number": 7, "title": "feat: 连接器", "state": "open",
     "author": {"username": "zhou"}, "source_branch": "feat_softfactory"},
]
COMMENTS = [{"user": {"username": "li"}, "created_at": "2026-12-20T11:00:00+08:00",
             "body": "复现了，是令牌没带"}]

WPS_SHEETS = [{"name": "订单表", "id": "s1", "rowCount": 12, "colCount": 5},
              {"name": "库存表", "id": "s2", "rowCount": 3}]
WPS_FIELDS = [{"name": "订单号", "type": "text"}, {"name": "金额", "type": "number"}]
WPS_RECORDS = [{"id": "rec1", "fields": {"订单号": "A-1", "金额": 199}},
               {"id": "rec2", "fields": {"订单号": "A-2", "金额": 88}}]


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # noqa: D401 - 测试里不刷日志
        return

    def _send(self, obj, code=200, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        auth = self.headers.get("Authorization") or ""
        if path == "/user/repos":
            if auth != "Bearer good":
                return self._send({"message": "unauthorized"}, 401)
            return self._send({"data": [REPO]}, 200, {"X-CNB-Total": "1"})
        m = re.match(r"^/corp/demo/-/issues/?$", path)
        if m:
            return self._send({"data": ISSUES, "total": len(ISSUES)})
        m = re.match(r"^/corp/demo/-/issues/(\d+)/comments$", path)
        if m:
            return self._send({"data": COMMENTS})
        m = re.match(r"^/corp/demo/-/issues/(\d+)$", path)
        if m:
            num = int(m.group(1))
            hit = next((x for x in ISSUES if x["number"] == num), None)
            return self._send(hit) if hit else self._send({"message": "not found"}, 404)
        m = re.match(r"^/corp/demo/-/pulls/?$", path)
        if m:
            return self._send({"data": PULLS, "total": len(PULLS)})
        m = re.match(r"^/corp/demo/-/pulls/(\d+)$", path)
        if m:
            num = int(m.group(1))
            hit = next((x for x in PULLS if x["number"] == num), None)
            return self._send(hit) if hit else self._send({"message": "not found"}, 404)
        return self._send({"message": "no such path: " + path}, 404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        m = re.match(r"^/api/v3/ide/file/([^/]+)/script/([^/]+)/sync_task$", path)
        if not m:
            return self._send({"message": "no such path: " + path}, 404)
        if self.headers.get("AirScript-Token") != "wps-token":
            return self._send({"code": -401, "msg": "令牌不对"}, 401)
        if m.group(1) != "F1" or m.group(2) != "S1":
            return self._send({"code": -404, "msg": "文件或脚本不存在"}, 404)
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8")
        argv = (json.loads(raw or "{}").get("Context") or {}).get("argv") or {}
        action = argv.get("action")
        data = None
        if action == "sheets":
            data = {"sheets": WPS_SHEETS}
        elif action == "fields":
            data = {"fields": WPS_FIELDS}
        elif action == "list":
            data = {"records": WPS_RECORDS}
        if data is None:
            inner = {"code": 400, "msg": "不认识的 action: %s" % action, "data": None}
        else:
            inner = {"code": 0, "msg": "", "data": data}
        # 脚本 return 的字符串落在 data.result
        return self._send({"code": 0, "msg": "", "data": {"result": json.dumps(inner, ensure_ascii=False)}})


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path))
    c.clear_cache()
    return tmp_path


@pytest.fixture(scope="module")
def fake():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:%d" % srv.server_address[1]
    srv.shutdown()


# ---------------------------------------------------------------- 地址可配

def _ctx(type_, **cfg):
    """插件的运行上下文：地址解析这类逻辑都收在 ctx.base_url() 上。"""
    return c.PluginCtx({"id": "x", "type": type_, **cfg}, {}, c.TYPES[type_])


def test_base_url_comes_from_config_not_code():
    cnb = c.plugins()["cnb"].module
    assert _ctx("cnb", baseUrl="https://cnb.corp.com/api").base_url() == "https://cnb.corp.com/api"
    assert _ctx("cnb", baseUrl="cnb.corp.com/api/").base_url() == "https://cnb.corp.com/api"
    assert _ctx("cnb").base_url() == "https://api.cnb.cool"
    assert _ctx("wps", baseUrl="https://kdocs.corp.com").base_url() == "https://kdocs.corp.com"
    # 网页地址从 API 地址推：公网去掉 api.，内网去掉尾部 /api
    assert cnb._web(_ctx("cnb", baseUrl="https://api.cnb.cool")) == "https://cnb.cool"
    assert cnb._web(_ctx("cnb", baseUrl="https://cnb.corp.com/api")) == "https://cnb.corp.com"


# ---------------------------------------------------------------- CNB

def test_cnb_probe_search_resolve_detail(home, fake):
    item = c.save_connector({"name": "CNB 内网", "type": "cnb", "baseUrl": fake,
                             "defaultRepo": "corp/demo", "token": "good"})
    steps = c.probe_connector(item["id"])["steps"]
    by = {s["key"]: s for s in steps}
    assert by["reach"]["ok"] is True
    assert by["auth"]["ok"] is True and "1 个仓库" in by["auth"]["detail"]
    assert by["repo"]["ok"] is True
    assert by["object"]["ok"] is True and "2 条 issue" in by["object"]["detail"]

    rows = c.search_objects(item["id"], "i", "", 10)
    assert [r["key"] for r in rows] == ["1", "2"]
    assert rows[0]["label"] == "#1 接口报 500"
    assert rows[0]["desc"].startswith("open · zhou")
    assert rows[0]["url"] == f"{fake}/corp/demo/-/issues/1"
    assert rows[0]["params"] == {"repo": "corp/demo", "number": "1"}

    pulls = c.search_objects(item["id"], "pr", "连接器", 10)
    assert [r["key"] for r in pulls] == ["7"]
    assert pulls[0]["label"].startswith("!7 ")

    one = c.resolve_ref(f"{item['id']}:i:1")
    assert one["params"]["repo"] == "corp/demo"

    det = c.detail_ref(f"{item['id']}:i:1", with_comments=True)
    assert "sync_task" in det["body"]
    assert det["labels"] == ["bug"]
    assert det["comments"][0]["user"] == "li"


def test_cnb_unreachable_reports_and_stops(home):
    item = c.save_connector({"name": "CNB 外部", "type": "cnb",
                             "baseUrl": "http://127.0.0.1:9", "defaultRepo": "corp/demo",
                             "token": "good"})
    steps = c.probe_connector(item["id"])["steps"]
    assert steps[0]["ok"] is False
    assert steps[1]["ok"] is None      # 连不上就别假装跑过认证


def test_cnb_search_without_repo_says_what_to_fix(home):
    item = c.save_connector({"name": "CNB", "type": "cnb", "baseUrl": "https://cnb.corp.com/api"})
    with pytest.raises(c.ConnectorError) as err:
        c.search_objects(item["id"], "i", "")
    assert err.value.code == "connector_need_repo"


# ---------------------------------------------------------------- WPS 云文档

def test_wps_probe_search_resolve_detail(home, fake):
    item = c.save_connector({"name": "WPS 多维表格", "type": "wps", "baseUrl": fake,
                             "defaultRepo": "F1/S1", "token": "wps-token"})
    steps = c.probe_connector(item["id"])["steps"]
    by = {s["key"]: s for s in steps}
    assert by["target"]["ok"] is True
    assert by["object"]["ok"] is True and "2 张表" in by["object"]["detail"]

    rows = c.search_objects(item["id"], "t", "订单", 10)
    assert [r["key"] for r in rows] == ["订单表"]
    assert rows[0]["desc"] == "数据表 · 12 行 · 5 列"

    one = c.resolve_ref(f"{item['id']}:t:订单表")
    assert "2 字段" in one["desc"]
    assert one["params"]["sheetId"] == "s1"

    det = c.detail_ref(f"{item['id']}:t:订单表")
    assert "订单号(text)" in det["body"]
    assert "订单号=A-1" in det["body"]

    with pytest.raises(c.ConnectorError) as err:
        c.resolve_ref(f"{item['id']}:t:没有这张表")
    assert err.value.code == "connector_not_found"
    assert "订单表" in err.value.hint


def test_wps_missing_ids_and_bad_token_stay_actionable(home, fake):
    item = c.save_connector({"name": "WPS", "type": "wps", "baseUrl": fake})
    with pytest.raises(c.ConnectorError) as err:
        c.search_objects(item["id"], "t", "", 5)
    assert err.value.code == "connector_need_repo"

    steps = c.probe_connector(item["id"])["steps"]
    assert steps[0]["ok"] is False                 # 没填 ID
    assert steps[1]["ok"] is None

    bad = c.save_connector({"name": "WPS 错令牌", "type": "wps", "baseUrl": fake,
                            "defaultRepo": "F1/S1", "token": "nope"}, "wps")
    steps = c.probe_connector(bad["id"])["steps"]
    assert steps[0]["ok"] is False
    assert steps[0]["key"] == "target"


def test_wps_ref_flows_into_context(home, fake):
    (home / "config.json").write_text(json.dumps({"connectorCtx": {"mode": "body"}}),
                                      encoding="utf-8")
    item = c.save_connector({"name": "WPS", "type": "wps", "baseUrl": fake,
                             "defaultRepo": "F1/S1", "token": "wps-token"})
    lines = c.context_lines("看下 @%s:t:订单表 里有啥" % item["id"])
    joined = "\n".join(lines)
    assert "订单表=A-1" in joined or "订单号=A-1" in joined
