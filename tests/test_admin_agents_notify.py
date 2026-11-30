"""管理台新增能力回归：Agent 增删改 / 通知通道 / 令牌使用统计。

全部在进程内跑，不启动端口、不真发通知。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autoloop import tokens as token_store  # noqa: E402
from autoloop.config import Config  # noqa: E402
from autoloop.kernel import Kernel  # noqa: E402
from autoloop.security import Guard  # noqa: E402
from autoloop.sources.http import HttpSource  # noqa: E402
from autoloop.store import Store  # noqa: E402
from autoloop.webapp import create_app  # noqa: E402


class FakeNotifier:
    def __init__(self):
        self.sent = []
        self.reloads = 0

    def reload(self):
        self.reloads += 1

    def deliver(self, notice):
        self.sent.append(notice)
        return [{"channel": "fake", "ok": True, "error": ""}]


class AdminApiTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp()) / "home"
        self.home.mkdir()
        (self.home / "rules.json").write_text(
            json.dumps({"rules": [{"name": "r1", "when": {"manual": True},
                                   "prompt": "x", "agent": "fake"}]}),
            encoding="utf-8")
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
        self.kernel.reload_rules()
        self.source = HttpSource(self.kernel, self.config, {})
        self.source.notifier = FakeNotifier()
        self.app = create_app(self.source)
        self.c = self.app.test_client()

    @staticmethod
    def _restore_home(old):
        if old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = old

    def _config(self) -> dict:
        return json.loads((self.home / "config.json").read_text(encoding="utf-8"))

    def test_agent_crud_and_default(self):
        r = self.c.get("/api/admin/agents")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["defaultAgent"], "fake")

        body = {"name": "alt", "adapter": "codex", "timeout": 120,
                "setDefault": True}
        r = self.c.post("/api/admin/agents", json=body)
        self.assertEqual(r.status_code, 200, r.get_json())
        data = self._config()
        self.assertIn("alt", data["agents"])
        self.assertEqual(data["defaultAgent"], "alt")
        self.assertEqual(data["agents"]["alt"]["adapter"], "codex")

        r = self.c.put("/api/admin/agents/alt", json={
            "command": [sys.executable, "-c", "print(2)"], "timeout": 60})
        self.assertEqual(r.status_code, 200, r.get_json())
        data = self._config()
        self.assertNotIn("adapter", data["agents"]["alt"])
        self.assertEqual(data["agents"]["alt"]["command"][0], sys.executable)

        # 默认 Agent 不能直接删；先切回 fake 再删
        r = self.c.delete("/api/admin/agents/alt")
        self.assertEqual(r.status_code, 409)
        r = self.c.put("/api/admin/agents/fake", json={"setDefault": True})
        self.assertEqual(r.status_code, 200)
        # fake 被规则引用，不带 force 应拒绝
        r = self.c.delete("/api/admin/agents/fake")
        self.assertEqual(r.status_code, 409)
        r = self.c.delete("/api/admin/agents/alt?force=1")
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertNotIn("alt", self._config()["agents"])

        # 最后一个不能删
        r = self.c.delete("/api/admin/agents/fake?force=1")
        self.assertEqual(r.status_code, 400)

    def test_agent_rejects_bad_spec(self):
        for body in (
            {"name": "x", "adapter": "no-such-adapter"},
            {"name": "x", "use": "command"},
            {"name": "x", "adapter": "claude-code", "timeout": 5},
            {"name": "bad/name", "command": ["x"]},
        ):
            r = self.c.post("/api/admin/agents", json=body)
            self.assertEqual(r.status_code, 400, (body, r.get_json()))

    def test_notify_save_and_test(self):
        body = {"channels": [
            {"name": "desk", "use": "desktop"},
            {"name": "hook", "use": "webhook", "kind": "slack",
             "url": "https://example.com/hook"},
        ], "notify": ["desk", "hook"], "notifyResult": False}
        r = self.c.post("/api/admin/notify", json=body)
        self.assertEqual(r.status_code, 200, r.get_json())
        data = self._config()
        self.assertEqual(data["channels"]["hook"]["kind"], "slack")
        self.assertEqual(data["notify"], ["desk", "hook"])
        self.assertFalse(data["notifyResult"])
        self.assertEqual(self.source.notifier.reloads, 1)

        r = self.c.get("/api/admin/notify")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["notify"], ["desk", "hook"])

        r = self.c.post("/api/admin/notify/test", json={"text": "hi"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["results"][0]["ok"])

    def test_notify_rejects_bad_channel(self):
        for row in (
            {"name": "x", "use": "sms"},
            {"name": "x", "use": "webhook", "url": "ftp://x"},
            {"name": "x", "use": "webhook", "kind": "teams",
             "url": "https://example.com"},
        ):
            r = self.c.post("/api/admin/notify", json={"channels": [row]})
            self.assertEqual(r.status_code, 400, (row, r.get_json()))

    def test_token_usage_is_listed(self):
        rec, raw = token_store.create(self.home, "访客", 7)
        touched = []
        g = Guard("127.0.0.1", 4199, "", (),
                  token_provider=lambda: token_store.valid(self.home),
                  usage_recorder=lambda tid: (touched.append(tid),
                                              token_store.touch(self.home, tid, "10.0.0.7")))
        self.assertEqual(g.role_of(raw), "guest")
        self.assertEqual(g.role_of(raw), "guest")  # 走缓存也应继续记使用
        self.assertEqual(touched, [rec["id"], rec["id"]])

        token_store.touch(self.home, rec["id"], "10.0.0.7")
        item = next(x for x in token_store.listing(self.home)
                    if x["id"] == rec["id"])
        self.assertGreaterEqual(item["useCount"], 3)
        self.assertEqual(item["lastIp"], "10.0.0.7")
        self.assertTrue(item["lastUsedAt"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
