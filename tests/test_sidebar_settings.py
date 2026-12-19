"""侧栏设置入口：一级菜单不再放「系统参数」，改到左下角齿轮。

锁三件事：
1) 一级菜单里没有指向 /admin 的 .nav 项；
2) 侧栏底部有 .rail-settings 且 href=/admin；
3) 英文环境下这个入口文案是 Settings。
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autoloop import i18n  # noqa: E402
from autoloop.config import Config  # noqa: E402
from autoloop.kernel import Kernel  # noqa: E402
from autoloop.sources.http import HttpSource  # noqa: E402
from autoloop.store import Store  # noqa: E402
from autoloop.webapp import create_app  # noqa: E402


class SidebarSettingsEntryTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp()) / "home"
        self.home.mkdir()
        (self.home / "config.json").write_text(json.dumps({
            "language": "zh", "agents": {}, "channels": {}, "notify": [],
            "hub": {"host": "127.0.0.1", "port": 4199},
        }), encoding="utf-8")
        old_home = os.environ.get("AGENT_AUTOLOOP_HOME")
        old_lang = i18n._language
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        i18n._language = "zh"
        self.addCleanup(self._restore, old_home, old_lang)

        config = Config.load(self.home / "config.json")
        kernel = Kernel(config, Store(self.home / "autoloop.db"))
        kernel.reload_rules()
        self.c = create_app(HttpSource(kernel, config, {})).test_client()

    @staticmethod
    def _restore(old_home, old_lang):
        i18n._language = old_lang
        if old_home is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = old_home

    def _page(self):
        r = self.c.get("/")
        self.assertEqual(r.status_code, 200)
        return r.get_data(as_text=True)

    def test_nav_has_no_settings_item(self):
        html = self._page()
        nav_block = re.search(r'<nav class="menu">(.*?)</nav>', html, re.S)
        self.assertIsNotNone(nav_block, "侧栏菜单结构变了，先修测试再改页面")
        self.assertNotIn('href="/admin"', nav_block.group(1))
        for label in ("会话", "目标", "自动化", "软件工厂"):
            self.assertIn(label, nav_block.group(1))

    def test_rail_settings_links_admin(self):
        html = self._page()
        m = re.search(r'<a class="rail-settings[^"]*" href="/admin"', html)
        self.assertIsNotNone(m, "左下角齿轮入口没渲染出来")
        self.assertIn("系统参数", html.split('class="rail-settings', 1)[1][:400])

    def test_rail_settings_english(self):
        i18n._language = "en"
        html = self._page()
        self.assertIn('class="rail-settings', html)
        tail = html.split('class="rail-settings', 1)[1][:1200]
        self.assertIn('aria-label="Settings"', tail)
        self.assertIn("<span>Settings</span>", tail)


if __name__ == "__main__":
    unittest.main()
