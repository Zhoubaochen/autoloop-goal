"""Confluence 连接器：对着一个真 HTTP 服务打一遍。

另一份 `test_connectors_confluence.py` 把 atlassian 客户端整个换成了假的，验的是
我们对返回值的映射；那一层永远不会发现「真实客户端发出去的是什么请求」。
内网最容易踩的三件事正好都在那一层：

1. 站点地址写成 `https://wiki/pages` 或带 `/rest/api` → 请求路径拼歪；
2. 认证方式——数据中心版要 Basic 账号密码，不是 Bearer Token；
3. 分页/查询参数——`get_all_spaces(limit=…)`、CQL 里的 `space="DEV"` 编码。

所以这里起一个只认 REST v1 形状的本地服务（真发 HTTP、真收 Basic 认证头），
让 atlassian-python-api 按正常路径去请求。
"""

from __future__ import annotations

import base64
import json
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from autoloop import connectors as c

USER, PWD = "readonly", "p@ss word"

SPACES = [{"key": "DEV", "name": "研发空间", "type": "global", "status": "current"},
          {"key": "OPS", "name": "运维空间", "type": "global", "status": "current"}]

PAGES = {
    "101": {"id": "101", "title": "接入规范", "space": {"key": "DEV"},
            "version": {"number": 3, "when": "2026-12-20T10:00:00.000+08:00",
                        "by": {"displayName": "小周"}},
            "body": {"storage": {"value":
                                 "<h1>接入规范</h1><p>先申请 <b>只读</b> 账号。</p>"
                                 "<table><tr><th>事项</th><th>负责人</th></tr>"
                                 "<tr><td>开权限</td><td>小周</td></tr></table>"}}},
    "202": {"id": "202", "title": "发布流程", "space": {"key": "OPS"},
            "version": {"number": 7, "when": "2026-12-19T10:00:00.000+08:00"},
            "body": {"storage": {"value": "<p>周五封版。</p>"}}},
}

seen: list[tuple[str, str, str]] = []      # (method, path, authorization)


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return

    def _send(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler 约定
        parsed = urllib.parse.urlparse(self.path)
        path, query = parsed.path, urllib.parse.parse_qs(parsed.query)
        auth = self.headers.get("Authorization") or ""
        seen.append(("GET", path, auth))

        want = "Basic " + base64.b64encode(f"{USER}:{PWD}".encode()).decode()
        if auth != want:
            return self._send({"message": "Basic authentication failed"}, 401)

        if path == "/rest/api/space":
            return self._send({"results": SPACES, "size": len(SPACES),
                               "limit": int((query.get("limit") or ["25"])[0])})
        m = re.fullmatch(r"/rest/api/space/([^/]+)", path)
        if m:
            hit = next((s for s in SPACES if s["key"] == m.group(1)), None)
            if not hit:
                return self._send({"message": "space not found"}, 404)
            return self._send(hit)
        # 数据中心版（cloud=False）的 cql 走 /rest/api/search，云版才是 /rest/api/content/search
        if path in ("/rest/api/search", "/rest/api/content/search"):
            cql = (query.get("cql") or [""])[0]
            rows = list(PAGES.values())
            if 'space="' in cql:
                key = cql.split('space="')[1].split('"')[0]
                rows = [p for p in rows if p["space"]["key"] == key]
            m2 = re.search(r'title\s*(=|~)\s*"([^"]*)"', cql)
            if m2:
                op, word = m2.group(1), m2.group(2)
                rows = [p for p in rows if (p["title"] == word if op == "=" else word in p["title"])]
            # CQL 里只要了摘要字段，就不回正文
            if "body.storage" not in (query.get("expand") or [""])[0]:
                rows = [{k: v for k, v in p.items() if k != "body"} for p in rows]
            return self._send({"results": rows, "size": len(rows), "totalSize": len(rows)})
        if path == "/rest/api/content":
            key = (query.get("spaceKey") or [""])[0]
            rows = [{k: v for k, v in p.items() if k != "body"}
                    for p in PAGES.values() if not key or p["space"]["key"] == key]
            return self._send({"results": rows, "size": len(rows)})
        m = re.fullmatch(r"/rest/api/content/(\d+)", path)
        if m:
            hit = PAGES.get(m.group(1))
            if not hit:
                return self._send({"message": "content not found"}, 404)
            if "body.storage" not in (query.get("expand") or [""])[0]:
                hit = {k: v for k, v in hit.items() if k != "body"}
            return self._send(hit)
        return self._send({"message": "no such endpoint: " + path}, 404)


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path))
    c.clear_cache()
    seen.clear()
    return tmp_path


@pytest.fixture(scope="module")
def fake():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:%d" % srv.server_address[1]
    srv.shutdown()


def _conn(fake) -> dict:
    return c.save_connector({"name": "内网 wiki", "type": "confluence", "baseUrl": fake,
                             "defaultRepo": "DEV", "user": USER, "token": PWD})


def test_probe_walks_all_four_steps(home, fake):
    item = _conn(fake)
    steps = c.probe_connector(item["id"])["steps"]
    by = {s["key"]: s for s in steps}
    assert by["cred"]["ok"] is True
    assert by["auth"]["ok"] is True and "2 个空间" in by["auth"]["detail"]
    # 探测顺手把可见空间回给界面，点一下就能填成默认空间
    assert [o["key"] for o in by["auth"]["options"]] == ["DEV", "OPS"]
    assert by["space"]["ok"] is True and "研发空间" in by["space"]["detail"]
    # 第四步按默认空间 DEV 数页面，OPS 的「发布流程」不应混进来
    assert by["object"]["ok"] is True and "1 个页面" in by["object"]["detail"]
    assert "接入规范" in by["object"]["detail"]


def test_requests_hit_rest_api_with_basic_auth(home, fake):
    """数据中心版：真发出去的是 /rest/api/... + Basic，不是 Bearer。"""
    item = _conn(fake)
    c.search_objects(item["id"], "p", "接入", 10)
    paths = [p for _m, p, _a in seen]
    # 数据中心版走 /rest/api/search；云版才是 content/search。两个都算对，但不能一个都没有
    assert any(p in ("/rest/api/search", "/rest/api/content/search") for p in paths)
    assert all(p.startswith("/rest/api/") for p in paths), paths
    basic = [a for _m, _p, a in seen if a.startswith("Basic ")]
    assert basic and all(a == basic[0] for a in basic), "认证头应当每次都是同一个 Basic"


def test_search_by_title_and_by_id(home, fake):
    item = _conn(fake)
    rows = c.search_objects(item["id"], "p", "接入", 10)
    assert [r["label"] for r in rows] == ["接入规范"]
    assert rows[0]["url"].endswith("pageId=101")
    # 直接贴数字 id：按 id 查，比标题模糊搜更准
    by_id = c.search_objects(item["id"], "p", "101", 10)
    assert by_id[0]["key"] == "101" and by_id[0]["label"] == "接入规范"


def test_resolve_detail_and_space_mismatch(home, fake):
    item = _conn(fake)
    one = c.resolve_ref(f"{item['id']}:p:101")
    assert one["label"] == "接入规范"
    det = c.detail_ref(f"{item['id']}:p:101")
    assert "先申请" in det["body"] and "只读" in det["body"]
    assert det["space"] == "DEV" and "v3" in det["state"]
    # 跨空间引用：说清楚这页不在那个空间，别只报 404
    with pytest.raises(c.ConnectorError) as err:
        c.resolve_ref(f"{item['id']}:s:OPS:p:101")
    assert err.value.code == "connector_not_found" and "DEV" in err.value.message


def test_rows_reads_the_page_table(home, fake):
    """待办源就是靠这个把页面里的表读成行列的。"""
    item = _conn(fake)
    got = c.plugin_call(item["id"], "rows", "p", "101", 50)
    assert got["columns"][:2] == ["事项", "负责人"]
    assert got["rows"][0]["cells"]["事项"] == "开权限"


def test_wrong_password_is_auth_error_not_a_crash(home, fake):
    item = c.save_connector({"name": "错密码", "type": "confluence", "baseUrl": fake,
                             "defaultRepo": "DEV", "user": USER, "token": "nope"})
    steps = c.probe_connector(item["id"])["steps"]
    by = {s["key"]: s for s in steps}
    assert by["cred"]["ok"] is True          # 凭据填了
    assert by["auth"]["ok"] is False         # 但对方不认
    assert "密码" in by["auth"]["detail"] or "认证" in by["auth"]["detail"]
    assert by["space"]["ok"] is None          # 认证没过就别假装往下走


def test_base_url_with_rest_suffix_says_what_to_fix(home, fake):
    """内网最常见的填错：把 /rest/api 也抄进站点地址。"""
    item = c.save_connector({"name": "抄错地址", "type": "confluence",
                             "baseUrl": fake + "/rest/api", "defaultRepo": "DEV",
                             "user": USER, "token": PWD})
    steps = c.probe_connector(item["id"])["steps"]
    by = {s["key"]: s for s in steps}
    assert by["auth"]["ok"] is False
    assert "rest/api" in by["auth"]["detail"].lower() or "404" in by["auth"]["detail"]
