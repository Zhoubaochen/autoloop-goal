"""定时任务「置为无效」与「下次执行时间」的单测：不依赖 flask，也不起服务。

覆盖三件本轮加的东西：
1. `next_cron_time()` 算出来的就是下一次真的会命中的那一分钟；
2. `rules.json` 里 `"enabled": false` 的规则不排期、不收事件（配置还在）；
3. 绑定 0.0.0.0 时给人看的地址是 127.0.0.1（通知卡片别点出 0.0.0.0）。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autoloop import clock  # noqa: E402
from autoloop.config import Rule, When, load_rules, next_cron_time  # noqa: E402
from autoloop.sources.cron import CronSource  # noqa: E402
from autoloop.sources.http import HttpSource  # noqa: E402

TZ = timezone(timedelta(hours=8))


class NextCronTimeTest(unittest.TestCase):
    def test_every_five_minutes(self):
        base = datetime(2026, 11, 9, 8, 3, tzinfo=TZ)
        got = next_cron_time("*/5 * * * *", base)
        self.assertEqual(got, datetime(2026, 11, 9, 8, 5, tzinfo=TZ))

    def test_daily_rolls_to_next_day(self):
        base = datetime(2026, 11, 9, 9, 30, tzinfo=TZ)
        got = next_cron_time("0 9 * * *", base)
        self.assertEqual(got, datetime(2026, 11, 10, 9, 0, tzinfo=TZ))

    def test_strictly_after_now(self):
        # 正好落在命中那一分钟上也必须往后挪，否则页面会显示「已经过去的时间」
        base = datetime(2026, 11, 9, 9, 0, 0, tzinfo=TZ)
        got = next_cron_time("0 9 * * *", base)
        self.assertEqual(got, datetime(2026, 11, 10, 9, 0, tzinfo=TZ))

    def test_weekday_only(self):
        # 2026-11-09 是周一；周一 9:00 之后的下一次应该是周二 9:00
        got = next_cron_time("0 9 * * 1-5", datetime(2026, 11, 9, 10, 0, tzinfo=TZ))
        self.assertEqual(got, datetime(2026, 11, 10, 9, 0, tzinfo=TZ))

    def test_impossible_expression_returns_none(self):
        self.assertIsNone(next_cron_time("0 0 30 2 *",
                                         datetime(2026, 11, 9, 0, 0, tzinfo=TZ)))

    def test_default_is_now(self):
        got = next_cron_time("* * * * *")
        self.assertIsNotNone(got)
        self.assertGreater(got, clock.now().replace(second=0, microsecond=0))


class RuleEnabledTest(unittest.TestCase):
    def test_load_rules_reads_enabled(self):
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "rules.json"
        path.write_text(json.dumps({"rules": [
            {"name": "开着的", "when": {"cron": "0 9 * * *"}, "prompt": "x"},
            {"name": "停用的", "when": {"cron": "0 9 * * *"}, "prompt": "x",
             "enabled": False},
        ]}, ensure_ascii=False), encoding="utf-8")
        rules = load_rules(path)
        by_name = {r.name: r for r in rules}
        self.assertTrue(by_name["开着的"].enabled)      # 老配置没这个字段 = 启用
        self.assertFalse(by_name["停用的"].enabled)

    def test_disabled_rule_is_not_scheduled(self):
        hits = []

        class FakeKernel:
            def __init__(self, rules):
                self.rules = {r.name: r for r in rules}
                self.events = {}

            def ingest_event(self, ev, source=""):
                hits.append(ev.object)
                return 1

        kernel = FakeKernel([
            Rule(name="enabled", when=When(cron="* * * * *"), to="agent"),
            Rule(name="disabled", when=When(cron="* * * * *"), to="agent",
                 enabled=False),
        ])
        src = CronSource(kernel, SimpleNamespace())
        src._last_minute = ""       # 强制本轮真的去匹配，而不是因为同一分钟跳过
        src._tick()
        self.assertEqual(hits, ["enabled"])


class UrlWildcardTest(unittest.TestCase):
    def test_wildcard_bind_maps_to_loopback(self):
        cfg = SimpleNamespace(hub={"host": "0.0.0.0", "port": 4177},
                              require_auth=True)
        src = HttpSource(None, cfg)
        self.assertEqual(src.host, "0.0.0.0")        # 绑定还是通配（对外能连）
        self.assertEqual(src.url(), "http://127.0.0.1:4177")

    def test_real_bind_keeps_host(self):
        cfg = SimpleNamespace(hub={"host": "192.168.1.5", "port": 4177},
                              require_auth=True)
        src = HttpSource(None, cfg)
        self.assertEqual(src.url(), "http://192.168.1.5:4177")


if __name__ == "__main__":
    unittest.main()
