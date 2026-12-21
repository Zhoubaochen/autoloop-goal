"""一级菜单与「会话」页：导航顺序、会话整页、embed 裸页、系统参数概览 tab。

对应工单 IL46QU：软件工厂的对话操作提到一级菜单，概览搬进系统参数。
"""
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

FAKE_ICODE = """import json, sys
req = json.loads(sys.stdin.read() or "{}")
print(json.dumps({"text": "跑完了", "receipt": {"status": "ok", "summary": "done"}},
                 ensure_ascii=False))
"""


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class NavChatBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()
        (self.home / "rules.json").write_text('{"rules": []}', encoding="utf-8")
        fake = self.tmp / "fake_icode.py"
        fake.write_text(FAKE_ICODE, encoding="utf-8")
        _write(self.home / "config.json", {
            "agents": {"fake": {"use": "icode", "binary": [sys.executable, str(fake)],
                                "timeout": 30}},
            "channels": {}, "notify": [],
            "hub": {"host": "127.0.0.1", "port": 4189},
        })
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
        self.app.config["GOAL_V3_HOME"] = str(self.tmp / "goals")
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

    def html(self, path):
        resp = self.client.get(path)
        self.assertEqual(resp.status_code, 200, path)
        return resp.get_data(as_text=True)


class NavOrderTest(NavChatBase):
    def test_top_nav_order(self):
        body = self.html("/")
        pos = [body.find(">%s<" % name) for name in ("会话", "目标", "自动化", "软件工厂", "系统参数")]
        self.assertTrue(all(p >= 0 for p in pos), pos)
        self.assertEqual(pos, sorted(pos), pos)

    def test_overview_leaves_nav(self):
        body = self.html("/")
        nav = body[body.find('class="menu"'):body.find("</nav>")]
        self.assertTrue(nav)
        self.assertNotIn('data-panel="overview"', nav)
        self.assertNotIn(">概览<", nav)

    def test_nav_links(self):
        body = self.html("/")
        self.assertIn('href="/factory/chat"', body)
        self.assertIn('href="/v3/"', body)
        self.assertIn("panel=rules", body)
        self.assertIn('href="/factory"', body)


class ChatPageTest(NavChatBase):
    def test_chat_page_renders(self):
        body = self.html("/factory/chat")
        self.assertIn("factory/api/assistant", body)
        self.assertIn("id=\"chatInput\"", body)
        # 输入框下方的用法提示：@ 引对象、/ 引 skill（能力边界那句话已从这里移进提示词）
        self.assertIn("引用 skill", body)

    def test_chat_page_lists_goals_and_rules(self):
        body = self.html("/factory/chat")
        for word in ("目标", "自动化规则", "系统参数"):
            self.assertIn(word, body)

    def test_chat_in_guard_whitelist(self):
        from autoloop.factory import web as fweb
        resp = self.client.get("/factory/chat")
        self.assertNotEqual(resp.status_code, 401)
        self.assertTrue(hasattr(fweb, "chat_page"))


class EmbedTest(NavChatBase):
    def test_embed_strips_chrome(self):
        body = self.html("/?embed=1&panel=overview")
        self.assertIn('class="embed"', body)
        self.assertNotIn('class="side"', body)

    def test_normal_page_keeps_sidebar(self):
        body = self.html("/")
        self.assertIn('class="side"', body)


class AdminOverviewTest(NavChatBase):
    def test_overview_iframe_is_framable(self):
        """概览 tab 是 iframe 内嵌，embed 页必须允许同站点框，其它页面照旧禁框。"""
        embed = self.client.get("/?panel=overview&embed=1")
        self.assertEqual(embed.headers.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertIn("frame-ancestors 'self'", embed.headers.get("Content-Security-Policy", ""))
        home = self.client.get("/")
        self.assertEqual(home.headers.get("X-Frame-Options"), "DENY")
        self.assertIn("frame-ancestors 'none'", home.headers.get("Content-Security-Policy", ""))

    def test_overview_tab_first(self):
        body = self.html("/admin")
        self.assertIn('data-asec="overview"', body)
        self.assertIn("/?panel=overview&embed=1", body)
        first = body.find('data-asec="overview"')
        for other in ('data-asec="general"', 'data-asec="agents"'):
            idx = body.find(other)
            if idx >= 0:
                self.assertLess(first, idx)


if __name__ == "__main__":
    unittest.main()
