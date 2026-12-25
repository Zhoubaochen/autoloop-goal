"""目标钉住到会话顶部：钉、撤、读，以及「钉了个不存在的目标」要挡住。

这块的价值在于抬头一句话能看清「我们在围着哪件事聊」，所以测试盯三件事：
只有真目标能钉上、钉上的东西读得回来、chat 详情里一次就带全（前端不用再打一次）。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from autoloop.config import Config  # noqa: E402
from autoloop.kernel import Kernel  # noqa: E402
from autoloop.sources.http import HttpSource  # noqa: E402
from autoloop.store import Store  # noqa: E402
from autoloop.webapp import create_app  # noqa: E402


class ChatGoalTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp()) / "home"
        self.home.mkdir()
        (self.home / "config.json").write_text(json.dumps({
            "agents": {}, "channels": {}, "notify": [],
            "hub": {"host": "127.0.0.1", "port": 4198},
        }), encoding="utf-8")

        old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        self.addCleanup(self._restore, old)

        self._goal("g_demo", "把日活做到 200", "not_met", 3)
        config = Config.load(self.home / "config.json")
        self.kernel = Kernel(config, Store(self.home / "autoloop.db"))
        self.source = HttpSource(self.kernel, config, {})
        self.c = create_app(self.source).test_client()
        self.cid = self.c.post("/factory/api/chats", json={"title": "聊聊"}).get_json()["chat"]["id"]

    def _restore(self, old):
        if old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = old
        shutil.rmtree(self.home.parent, ignore_errors=True)

    def _goal(self, gid, title, status, n_checks):
        d = self.home / "goal_v3" / gid
        d.mkdir(parents=True, exist_ok=True)
        checks = [{"id": "C%d" % (i + 1), "type": "metric", "target": ">= %d" % (i + 1)}
                  for i in range(n_checks)]
        (d / "goal.json").write_text(json.dumps({
            "id": gid, "title": title, "outcome": "outcome of " + gid,
            "status": status, "checks": checks,
        }), encoding="utf-8")

    def _pin(self, gid):
        return self.c.post("/factory/api/chats/%s/goal" % self.cid, json={"goal_id": gid})

    def test_new_chat_has_no_goal(self):
        r = self.c.get("/factory/api/chats/%s/goal" % self.cid).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["goal_id"], "")
        self.assertIsNone(r["goal"])

    def test_pin_and_read_back(self):
        r = self._pin("g_demo")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        body = r.get_json()
        self.assertEqual(body["goal"]["title"], "把日活做到 200")
        self.assertEqual(body["goal"]["status"], "not_met")
        self.assertEqual(body["goal"]["checks"], 3)

        again = self.c.get("/factory/api/chats/%s/goal" % self.cid).get_json()
        self.assertEqual(again["goal_id"], "g_demo")
        self.assertEqual(again["goal"]["id"], "g_demo")

    def test_chat_detail_carries_goal(self):
        """打开会话一次就拿到抬头，不用前端再打一次。"""
        self._pin("g_demo")
        chat = self.c.get("/factory/api/chats/%s" % self.cid).get_json()
        self.assertEqual(chat["goal"]["title"], "把日活做到 200")

    def test_unpin_with_empty_id(self):
        self._pin("g_demo")
        r = self._pin("")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["goal_id"], "")
        self.assertIsNone(self.c.get("/factory/api/chats/%s/goal" % self.cid).get_json()["goal"])

    def test_unknown_goal_is_404(self):
        """钉一个不存在的目标不能默默写进去——否则抬头会永远显示一条查不到的东西。"""
        r = self._pin("g_nope")
        self.assertEqual(r.status_code, 404)
        self.assertEqual(self.c.get("/factory/api/chats/%s/goal" % self.cid).get_json()["goal_id"], "")

    def test_unknown_chat_is_404(self):
        r = self.c.post("/factory/api/chats/nope/goal", json={"goal_id": "g_demo"})
        self.assertEqual(r.status_code, 404)

    def test_pinning_does_not_touch_messages(self):
        """换抬头不该丢消息，也不该动原生 session：这套只写 goal_id 一列。"""
        self.c.post("/factory/api/chats/%s/messages" % self.cid, json={"content": "第一句"})
        before = self.c.get("/factory/api/chats/%s" % self.cid).get_json()["messages"]
        self._pin("g_demo")
        after = self.c.get("/factory/api/chats/%s" % self.cid).get_json()["messages"]
        self.assertEqual(len(before), len(after))


if __name__ == "__main__":
    unittest.main()
