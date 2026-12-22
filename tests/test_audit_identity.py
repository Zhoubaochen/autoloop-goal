"""审计日志、按 IP 认人、增量同步、后台跑着的那一轮。

用户原话：探明「谁从哪个 IP 动了什么，免得有人搞破坏」；「会话里默认显示访问 IP
作昵称，可加备注，多人同时在一段会话里能群聊」；「切到别的页面再回来看不到
Agent 的回复，但后台还在跑」。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from autoloop import audit
from autoloop.factory import live
from autoloop.factory.chats import ChatStore
from autoloop.identity import IdentityStore, default_name


# ---------- 审计 ----------
def _log(tmp_path) -> audit.AuditLog:
    return audit.AuditLog(tmp_path / "audit.sqlite3")


def test_describe_says_what_happened(tmp_path):
    assert audit.describe("POST", "/factory/api/rules")[0] == "新建自动化规则"
    assert audit.describe("DELETE", "/factory/api/connectors/x")[0] == "删除连接器"
    assert audit.describe("POST", "/factory/api/assistant/stream")[0] == "在会话里发问"
    assert audit.describe("GET", "/factory/chat")[0] == "打开页面"


def test_audit_keeps_ip_and_change(tmp_path):
    log = _log(tmp_path)
    log.record(ip="192.168.1.9", actor="小周", method="POST",
               path="/factory/api/rules", action="新建自动化规则",
               target="/factory/api/rules", status=200, kind="change")
    rows = log.query()
    assert len(rows) == 1 and rows[0]["ip"] == "192.168.1.9"
    assert rows[0]["actor"] == "小周" and rows[0]["kind"] == "change"


def test_audit_filters(tmp_path):
    log = _log(tmp_path)
    log.record(ip="10.0.0.1", actor="A", path="/api/config", kind="change")
    log.record(ip="10.0.0.2", actor="B", path="/factory/chat", kind="visit")
    assert [r["ip"] for r in log.query(ip="10.0.0.2")] == ["10.0.0.2"]
    assert [r["ip"] for r in log.query(kind="change")] == ["10.0.0.1"]
    assert [r["actor"] for r in log.query(q="config")] == ["A"]


def test_audit_today_and_ips(tmp_path):
    log = _log(tmp_path)
    log.record(ip="10.0.0.1", kind="change")
    log.record(ip="10.0.0.1", kind="visit")
    log.record(ip="10.0.0.2", kind="denied", status=403)
    today = log.today()
    assert today["n"] == 3 and today["ips"] == 2
    assert today["changes"] == 1 and today["denied"] == 1
    assert [r["ip"] for r in log.ips()][0] == "10.0.0.2"


def test_audit_survives_reopen(tmp_path):
    _log(tmp_path).record(ip="10.0.0.1", kind="change")
    assert len(_log(tmp_path).query()) == 1, "重启服务后审计不能没了"


def test_audit_does_not_store_body(tmp_path):
    log = _log(tmp_path)
    log.record(ip="1.1.1.1", path="/login", ua="x" * 900)
    row = log.query()[0]
    assert len(row["ua"]) <= 200, "UA 要截断，别把整条 header 存进去"


# ---------- 认人 ----------
def test_local_shows_as_benji():
    assert default_name("127.0.0.1") == "本机"
    assert default_name("192.168.1.9") == "192.168.1.9"


def test_identity_default_is_ip(tmp_path):
    st = IdentityStore(tmp_path / "id.sqlite3")
    rec = st.get("192.168.1.9")
    assert rec["label"] == "192.168.1.9" and rec["isDefault"] is True


def test_identity_alias_and_note(tmp_path):
    st = IdentityStore(tmp_path / "id.sqlite3")
    rec = st.set("192.168.1.9", alias=" 小周 \n", note="三楼")
    assert rec["label"] == "小周" and rec["isDefault"] is False
    assert rec["note"] == "三楼"
    assert st.get("192.168.1.9")["label"] == "小周", "重启后昵称要还在"
    # 只改备注，昵称别被清空
    again = st.set("192.168.1.9", note="四楼")
    assert again["alias"] == "小周" and again["note"] == "四楼"


def test_identity_truncates(tmp_path):
    st = IdentityStore(tmp_path / "id.sqlite3")
    rec = st.set("1.2.3.4", alias="名" * 100, note="备" * 500)
    assert len(rec["alias"]) <= 24 and len(rec["note"]) <= 120


def test_identity_needs_ip(tmp_path):
    st = IdentityStore(tmp_path / "id.sqlite3")
    try:
        st.set("", alias="x")
    except ValueError:
        return
    raise AssertionError("没有 IP 应该拒绝，否则会把昵称写到空行上")


# ---------- 会话记录谁说的 ----------
def test_message_keeps_who_said_it(tmp_path):
    st = ChatStore(tmp_path / "chat.sqlite3")
    cid = st.create()["id"]
    st.append(cid, "user", "我改一下", by="小周")
    st.append(cid, "bot", "好")
    rows = st.messages(cid)
    assert rows[0]["by"] == "小周" and rows[1]["by"] in ("", None)


def test_sync_takes_only_new_messages(tmp_path):
    st = ChatStore(tmp_path / "chat.sqlite3")
    cid = st.create()["id"]
    first = st.append(cid, "user", "一", by="A")["id"]
    st.append(cid, "bot", "二")
    assert st.last_id(cid) > first
    newer = st.messages(cid, after=first)
    assert [m["content"] for m in newer] == ["二"]
    assert st.messages(cid, after=st.last_id(cid)) == []


# ---------- 后台还在跑的那一轮 ----------
def test_live_tracks_progress_and_text():
    live.start("c_live", turn="t1", by="小周", ip="10.0.0.1")
    live.stage("c_live", "正在读工单")
    live.append("c_live", "先看")
    live.append("c_live", "一眼")
    rec = live.get("c_live")
    assert rec["by"] == "小周" and rec["stage"] == "正在读工单"
    assert rec["text"] == "先看一眼"
    assert live.busy("c_live") is True
    live.finish("c_live")
    assert live.get("c_live") is None and live.busy("c_live") is False


def test_live_keeps_tail_only():
    live.start("c_long")
    live.append("c_long", "x" * 30000)
    assert len(live.get("c_long")["text"]) <= 20000, "正文只留尾巴，别把内存吃满"
    live.finish("c_long")


# ---------- 端到端：审计真的落了、昵称真的能改 ----------
FAKE_ICODE = """import json, sys
req = json.loads(sys.stdin.read() or "{}")
print(json.dumps({"text": "好", "receipt": {"status": "ok", "summary": "done"}},
                 ensure_ascii=False))
"""


class AuditAndMeBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()
        (self.home / "rules.json").write_text('{"rules": []}', encoding="utf-8")
        fake = self.tmp / "fake_icode.py"
        fake.write_text(FAKE_ICODE, encoding="utf-8")
        (self.home / "config.json").write_text(json.dumps({
            "agents": {"fake": {"use": "icode", "binary": [sys.executable, str(fake)],
                                "timeout": 30}},
            "channels": {}, "notify": [],
            "hub": {"host": "127.0.0.1", "port": 4187},
        }), encoding="utf-8")
        self.old_home = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)

        from autoloop.config import Config
        from autoloop.kernel import Kernel
        from autoloop.store import Store
        from autoloop.sources.http import HttpSource
        from autoloop.webapp import create_app
        self.config = Config.load(self.home / "config.json")
        self.store = Store(self.home / "autoloop.db")
        self.kernel = Kernel(self.config, self.store)
        self.kernel.reload_rules()
        self.source = HttpSource(self.kernel, self.config, {})
        self.app = create_app(self.source)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        if self.old_home is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self.old_home
        try:
            self.store.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)


class AuditMiddlewareTest(AuditAndMeBase):
    def test_page_visit_is_recorded_with_ip(self):
        self.client.get("/")
        log = self.app.extensions["al_audit"]
        rows = log.query(kind="visit")
        assert rows and rows[0]["ip"], "打开页面要记 IP"
        assert rows[0]["action"] == "打开页面"

    def test_change_is_recorded(self):
        self.client.post("/factory/api/me", json={"alias": "小周"})
        rows = self.app.extensions["al_audit"].query(kind="change")
        assert rows, "改东西要进审计"
        assert rows[0]["ip"]

    def test_static_and_watch_are_skipped(self):
        self.client.get("/favicon.ico")
        self.client.post("/factory/api/chat-mentions", json={"text": "@"})
        log = self.app.extensions["al_audit"]
        assert log.query() == [], "图标、心跳、@ 引用解析都不该占审计表"

    def test_old_audit_url_redirects_into_admin(self):
        """/audit 已经并进「系统参数」页的 tab，老书签只能跳过去，不能留两个页面。"""
        resp = self.client.get("/audit")
        assert resp.status_code in (301, 302, 308)
        assert "/admin" in (resp.headers.get("Location") or "")
        assert "#audit" in (resp.headers.get("Location") or "")

    def test_audit_api_returns_rows_and_stats(self):
        self.client.get("/")
        d = self.client.get("/api/admin/audit").get_json()
        assert d["ok"] is True
        assert d["today"]["n"] >= 1
        assert any("打开页面" in (r["action"] or "") for r in d["rows"]), d["rows"][:2]
        assert d["ips"]
        only_change = self.client.get("/api/admin/audit?kind=change").get_json()
        assert all(r["kind"] == "change" for r in only_change["rows"])

    def test_audit_api_itself_is_not_recorded(self):
        """审计页翻一次就写一条的话，表里全是审计页自己，看的人越多越脏。"""
        self.client.get("/api/admin/audit")
        self.client.get("/api/admin/audit?kind=change")
        rows = self.app.extensions["al_audit"].query()
        assert not [r for r in rows if r["path"] == "/api/admin/audit"]

    def test_admin_page_has_audit_tab(self):
        """审计得在系统参数页里，不是顶栏另一个独立页面。"""
        body = self.client.get("/admin").get_data(as_text=True)
        assert 'data-asec="audit"' in body
        assert "/api/admin/audit" in body

    def test_audit_shows_the_nickname_of_that_ip(self):
        """没令牌的访客靠 IP 认人：起过名字后，审计里就直接是他的名字。"""
        self.client.post("/factory/api/me", json={"alias": "小周"})
        self.client.post("/factory/api/me", json={"alias": "小周"})
        rows = self.app.extensions["al_audit"].query(kind="change")
        assert any(r["actor"] == "小周" for r in rows), rows[:3]


class MeTest(AuditAndMeBase):
    def test_me_defaults_to_ip(self):
        d = self.client.get("/factory/api/me").get_json()
        assert d["ok"] and d["me"]["ip"]
        assert d["me"]["isDefault"] is True

    def test_rename_and_note(self):
        d = self.client.post("/factory/api/me",
                             json={"alias": "小周", "note": "三楼"}).get_json()
        assert d["me"]["label"] == "小周" and d["me"]["note"] == "三楼"
        again = self.client.get("/factory/api/me").get_json()
        assert again["me"]["label"] == "小周"

    def test_chat_sync_endpoint(self):
        cid = self.client.post("/factory/api/chats", json={"title": "t"}).get_json()["chat"]["id"]
        chats = self.app.extensions["factory_chats"]   # POST /api/chats 时已经建好
        mid = chats.append(cid, "user", "我说的", by="小周")["id"]
        chats.append(cid, "bot", "别人接的话")
        d = self.client.get(f"/factory/api/chats/{cid}/sync?after=0").get_json()
        assert d["ok"] and d["messages"] == [] and d["last"] >= mid
        d2 = self.client.get(f"/factory/api/chats/{cid}/sync?after={mid}").get_json()
        assert [m["content"] for m in d2["messages"]] == ["别人接的话"]
        assert "live" in d2
