"""失败重试 / 连续失败自动停用 与 cron 预览的单测。

不依赖 flask、不起服务：直接建 Kernel + 临时数据目录，手动把任务判失败，
看「重试有没有排上」「连败到阈值有没有真的把 rules.json 里的开关关掉」。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autoloop.config import (Config, set_rule_enabled,  # noqa: E402
                              upcoming_cron_times)
from autoloop.kernel import Kernel  # noqa: E402
from autoloop.protocol import Event  # noqa: E402
from autoloop.store import Store  # noqa: E402

TZ = timezone(timedelta(hours=8))


class CronPreviewTest(unittest.TestCase):
    def test_five_next_times_for_weekdays(self):
        times = upcoming_cron_times("0 9 * * 1-5", count=5,
                                    after=datetime(2026, 11, 9, 10, 0, tzinfo=TZ))
        self.assertEqual([t.strftime("%m-%d %H:%M") for t in times],
                         ["11-10 09:00", "11-11 09:00", "11-12 09:00",
                          "11-13 09:00", "11-16 09:00"])

    def test_bad_expression_raises(self):
        with self.assertRaises(ValueError):
            upcoming_cron_times("0 9 * *", count=5)

    def test_impossible_expression_is_empty(self):
        self.assertEqual(upcoming_cron_times("0 0 30 2 *", count=5), [])


class RetryAndDisableTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="alretry-"))
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        self.rules_path = self.home / "rules.json"
        self.config = Config(agents={
            "fake": {"use": "command", "command": [sys.executable, "-c", "print('x')"]},
        })
        self.store = Store(self.home / "autoloop.db")

    def tearDown(self):
        os.environ.pop("AGENT_AUTOLOOP_HOME", None)

    def _kernel(self, retry=2, delay=1, fail_limit=3, enabled=True):
        self.rules_path.write_text(json.dumps({"rules": [{
            "name": "r", "when": {"cron": "0 9 * * *"}, "prompt": "x",
            "agent": "fake", "retry": retry, "retryDelay": delay,
            "failLimit": fail_limit, "enabled": enabled,
        }]}, ensure_ascii=False), encoding="utf-8")
        k = Kernel(self.config, self.store)
        k.reload_rules()
        return k

    def _dispatch(self, kernel):
        ev = Event(type="cron.r", object="r", source="cron", data={})
        self.assertEqual(kernel.ingest_event(ev, source="cron"), 1)
        return max(kernel.jobs.values(), key=lambda j: j.created)

    def _fire_all(self, kernel):
        for r in kernel.due_retries():
            kernel.fire_retry(r)

    def test_failure_schedules_retry(self):
        k = self._kernel()
        job = self._dispatch(k)
        k._fail_job(job, "boom")
        self.assertEqual(len(k.retries), 1)
        r = next(iter(k.retries.values()))
        self.assertEqual(r.attempt, 1)
        self.assertEqual(r.rule, "r")

    def test_retry_fires_with_attempt_and_stops_at_limit(self):
        k = self._kernel(retry=2, fail_limit=0)
        job = self._dispatch(k)
        k._fail_job(job, "第一次失败")
        r = next(iter(k.retries.values()))
        r.at_ts = time.time() - 1          # 不等真实 1 秒，直接到点
        self._fire_all(k)
        self.assertEqual(len(k.retries), 0)
        new_job = max(k.jobs.values(), key=lambda j: j.created)
        self.assertEqual(new_job.attempt, 1)
        self.assertEqual(new_job.status, "queued")

        k._fail_job(new_job, "第二次失败")
        self.assertEqual(len(k.retries), 1)     # 还有一次额度（retry=2）
        r2 = next(iter(k.retries.values()))
        r2.at_ts = time.time() - 1
        self._fire_all(k)
        job3 = max(k.jobs.values(), key=lambda j: j.created)
        self.assertEqual(job3.attempt, 2)

        k._fail_job(job3, "第三次失败")
        self.assertEqual(len(k.retries), 0)      # 额度用完，不再重试

    def test_manual_failure_does_not_retry(self):
        k = self._kernel(retry=3, fail_limit=0)
        job = self._dispatch(k)
        k._fail_job(job, "用户手动标失败", retry=False)
        self.assertEqual(len(k.retries), 0)
        self.assertEqual(k._fail_streak.get("r"), 1)

    def test_consecutive_failures_disable_rule(self):
        k = self._kernel(retry=0, fail_limit=2)
        job = self._dispatch(k)
        k._fail_job(job, "坏一次")
        self.assertTrue(k.rules["r"].enabled)            # 第一次还不够
        k._fail_job(job, "坏两次")
        self.assertFalse(k.rules["r"].enabled)
        data = json.loads(self.rules_path.read_text(encoding="utf-8"))
        self.assertEqual(data["rules"][0]["enabled"], False)   # 真的写盘了
        self.assertEqual(k._fail_streak["r"], 2)
        # 停用后不再排期
        ev = Event(type="cron.r", object="r", source="cron", data={})
        self.assertEqual(k.ingest_event(ev, source="cron"), 0)

    def test_success_resets_streak(self):
        k = self._kernel(retry=0, fail_limit=2)
        job = self._dispatch(k)
        k._fail_job(job, "坏一次")
        self.assertEqual(k._fail_streak["r"], 1)
        # 人工把这条判完成，等于「人确认它没问题」，连败计数必须清零
        k.override_job(job.id, "done", "人确认没问题")
        self.assertEqual(k._fail_streak.get("r", 0), 0)

    def test_retry_dropped_when_rule_disabled_midway(self):
        k = self._kernel(retry=2, fail_limit=0)
        job = self._dispatch(k)
        k._fail_job(job, "boom")
        r = next(iter(k.retries.values()))
        r.at_ts = time.time() - 1
        set_rule_enabled(self.home, "r", False)   # 重试排上之后用户手动停用了
        jobs_before = len(k.jobs)
        k.fire_retry(r)
        self.assertEqual(len(k.jobs), jobs_before)   # 不再派发


if __name__ == "__main__":
    unittest.main()
