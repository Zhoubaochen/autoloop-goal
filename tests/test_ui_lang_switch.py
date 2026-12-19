"""语言切换回归：POST /api/ui/lang 必须落盘 config.json 并改进程语言。

用户报的「切了中文菜单还是英文」本质是前端本地记忆与服务端渲染语言不一致，
所以这里锁两件事：
1) 接口本身写 config.json + 切进程语言；
2) 非法语言被拒，不写盘。
"""

from __future__ import annotations

import json
import os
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


class UiLangApiTest(unittest.TestCase):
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

    def _lang_on_disk(self):
        return json.loads((self.home / "config.json").read_text(encoding="utf-8")).get("language")

    def test_switch_to_en_persists_and_applies(self):
        r = self.c.post("/api/ui/lang", json={"lang": "en"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json(), {"ok": True, "lang": "en"})
        self.assertEqual(self._lang_on_disk(), "en")
        self.assertEqual(i18n.get_language(), "en")
        # 页面渲染真的跟着变，而不是只有接口返回
        html = self.c.get("/factory/").get_data(as_text=True)
        self.assertIn("Software factory", html)

    def test_switch_back_to_zh(self):
        self.c.post("/api/ui/lang", json={"lang": "en"})
        r = self.c.post("/api/ui/lang", json={"lang": "zh"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self._lang_on_disk(), "zh")
        self.assertEqual(i18n.get_language(), "zh")

    def test_reject_unknown_lang(self):
        r = self.c.post("/api/ui/lang", json={"lang": "fr"})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.get_json()["ok"])
        self.assertEqual(self._lang_on_disk(), "zh")


if __name__ == "__main__":
    unittest.main()
