"""自动化规则列表页的空值容错回归：rules.json 坏数据不能让列表页 500 / 崩掉。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autoloop.config import Config  # noqa: E402
from autoloop.kernel import Kernel  # noqa: E402
from autoloop.sources.http import HttpSource  # noqa: E402
from autoloop.store import Store  # noqa: E402
from autoloop.webapp import create_app  # noqa: E402


class RulesListNullSafetyTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp()) / "home"
        self.home.mkdir()
        (self.home / "config.json").write_text(json.dumps({
            "agents": {"fake": {"use": "command",
                                "command": [sys.executable, "-c", "print(1)"]}},
            "channels": {}, "notify": [],
            "hub": {"host": "127.0.0.1", "port": 4199},
        }), encoding="utf-8")
        old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        self.addCleanup(self._restore_home, old)
        self.config = Config.load(self.home / "config.json")
        self.kernel = Kernel(self.config, Store(self.home / "autoloop.db"))
        self.source = HttpSource(self.kernel, self.config, {})
        self.c = create_app(self.source).test_client()

    @staticmethod
    def _restore_home(old):
        if old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = old

    def test_rules_list_survives_bad_payloads(self):
        for raw in ('{"rules": null}', '{"rules": "oops"}', '{"rules": 123}',
                    '{"rules": [null, 42, "bad"]}', '{}'):
            with self.subTest(raw=raw):
                (self.home / "rules.json").write_text(raw, encoding="utf-8")
                resp = self.c.get("/api/rules")
                self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
                self.assertIsInstance(resp.get_json()["rules"], list)

    def test_rules_list_still_renders_valid_rules(self):
        (self.home / "rules.json").write_text(json.dumps({
            "rules": [None, 42, {"name": "周报提醒", "when": {"cron": "0 18 * * 5"},
                                 "to": "agent", "prompt": "写周报", "enabled": True}]
        }, ensure_ascii=False), encoding="utf-8")
        resp = self.c.get("/api/rules")
        self.assertEqual(resp.status_code, 200)
        rows = resp.get_json()["rules"]
        self.assertEqual([r["name"] for r in rows], ["周报提醒"])


if __name__ == "__main__":
    unittest.main()
