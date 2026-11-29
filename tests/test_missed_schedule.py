"""0.15.5：当天错过定时调度的标记与管理员手动补跑。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop import clock  # noqa: E402
from autoloop.config import Config  # noqa: E402
from autoloop.kernel import Job, Kernel  # noqa: E402
from autoloop.protocol import Event  # noqa: E402
from autoloop.store import Store  # noqa: E402

MAIN = "main-token-32-chars-abcdefghijkl"


class MissedScheduleTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / "config.json").write_text(json.dumps({
            "agents": {"a": {"use": "command",
                             "command": [sys.executable, "-c", "print('ok')"],
                             "timeout": 30}},
            "hub": {"host": "127.0.0.1", "port": 4331},
            "channels": {"desktop": {"use": "desktop"}}, "notify": [],
        }), encoding="utf-8")
        (self.home / "rules.json").write_text(json.dumps({"rules": [
            {"name": "daily", "when": {"cron": "30 9 * * *"},
             "to": "a", "prompt": "日报", "agent": "a"},
        ]}, ensure_ascii=False), encoding="utf-8")
        self._old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        self.store = Store(self.home / "missed.db")
        self.cfg = Config.load(self.home / "config.json")
        self.kernel = Kernel(self.cfg, self.store)
        self.kernel.reload_rules()
        # 这些用例按“今天 9:30 已过”来测补跑；固定时钟，避免早上跑套件时
        # 9:30 还没到、错过次数为 0 导致假失败。
        fixed = clock.now().replace(hour=10, minute=0, second=0, microsecond=0)
        self._clock_patch = mock.patch.object(clock, "now", return_value=fixed)
        self._clock_patch.start()

    def tearDown(self):
        self._clock_patch.stop()
        self.store.close()
        if self._old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old
        self._tmp.cleanup()

    def test_detects_missed_and_event_clears_it(self):
        now = clock.now().replace(hour=10, minute=0, second=0, microsecond=0)
        miss = self.kernel.cron_missed_today("daily", "30 9 * * *", now=now)
        self.assertEqual(miss["count"], 1)
        self.assertEqual(miss["times"], [
            now.replace(hour=9, minute=30, second=0, microsecond=0)
            .isoformat(timespec="minutes")])

        ev = Event(type="cron.daily", object="daily", source="cron",
                   ts=now.replace(hour=9, minute=30).isoformat(timespec="minutes"))
        self.kernel.events[ev.id] = ev.to_dict()
        miss2 = self.kernel.cron_missed_today("daily", "30 9 * * *", now=now)
        self.assertEqual(miss2["count"], 0)

    def test_makeup_covers_latest_missed_once(self):
        made = self.kernel.trigger_cron_makeup("daily")
        self.assertEqual(made, 1)
        miss = self.kernel.cron_missed_today("daily", "30 9 * * *")
        self.assertEqual(miss["count"], 0)
        # 已经补过，再点一次不会重复触发
        self.assertEqual(self.kernel.trigger_cron_makeup("daily"), 0)
        self.assertIn("没有检测到错过的调度", self.kernel.last_dispatch_reason)

    def test_blocked_makeup_does_not_cover_missed(self):
        self.kernel.jobs["job_wait"] = Job(
            id="job_wait", rule="daily", agent="a", cwd="", prompt="等拍板",
            event_id="e0", etype="cron.daily", object="daily", hop=1,
            status="waiting")
        self.assertEqual(self.kernel.trigger_cron_makeup("daily"), 0)
        self.assertIn("拍板", self.kernel.last_dispatch_reason)
        miss = self.kernel.cron_missed_today("daily", "30 9 * * *")
        self.assertEqual(miss["count"], 1, "没建出 Job 就不能抹掉错过次数")

    def test_rules_api_exposes_missed_and_makeup(self):
        try:
            from flask import Flask  # noqa: F401
        except ImportError:
            self.skipTest("没装 flask")
        from autoloop.webapp import create_app

        class Src:
            def __init__(self, kernel, config):
                self.kernel = kernel
                self.config = config
                self.host = "127.0.0.1"
                self.port = 4331
                self.source_key = ""
                self.owner_key = ""
                self.access_token_hash = ""
                self.cli_key = ""

        c = create_app(Src(self.kernel, self.cfg)).test_client()
        row = next(x for x in c.get("/api/rules").get_json()["rules"]
                   if x["name"] == "daily")
        self.assertEqual(row["missedToday"], 1)
        self.assertTrue(row["missedTimes"])

        r = c.post("/api/rules/daily/makeup")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()["jobs"], 1)
        row2 = next(x for x in c.get("/api/rules").get_json()["rules"]
                    if x["name"] == "daily")
        self.assertEqual(row2["missedToday"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
