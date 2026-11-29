"""cron 建议：看现有定时，避开高峰；不是拍一个固定值。"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop.cron_suggest import inspect_cron, suggest_cron  # noqa: E402


class CronSuggestTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 26, 12, 0)

    def test_empty_schedule_gets_weekday_default(self):
        r = suggest_cron([], self.now)
        self.assertEqual(r["cron"], "30 9 * * 1-5")
        self.assertIn("没有其他定时任务", r["reason"])
        self.assertTrue(r["times"])

    def test_existing_nine_oclock_is_avoided(self):
        r = suggest_cron(["0 9 * * *"], self.now)
        self.assertNotEqual(r["cron"].split()[1], "9")
        self.assertIn("09:00", r["reason"])
        self.assertIn("30 分钟没有其他任务", r["reason"])

    def test_busy_all_day_falls_back_to_least_conflict(self):
        r = suggest_cron(["*/30 * * * *", "0 9 * * *"], self.now)
        self.assertTrue(r["cron"])
        self.assertIn("冲突最少", r["reason"])

    def test_bad_expression_is_ignored(self):
        r = suggest_cron(["坏掉的 cron", "0 9 * * *"], self.now)
        self.assertEqual(r["existing"], 1)
        self.assertNotEqual(r["cron"].split()[1], "9")

    def test_density_counts_the_time_slot_user_typed(self):
        r = inspect_cron("0 9 * * *", [
            {"name": "日报", "cron": "0 9 * * *"},
            {"name": "巡检", "cron": "30 8 * * *"},
        ], self.now)
        self.assertEqual(r["cron"], "0 9 * * *")
        self.assertEqual(r["existing"], 2)
        self.assertEqual(r["near_runs"], 5)
        self.assertEqual(r["occurrences"][0]["at"], "2026-11-27T09:00")
        self.assertEqual(r["occurrences"][0]["exact"], ["日报"])
        self.assertIn("日报", r["summary"])
        self.assertNotIn("2026-", r["summary"])

    def test_density_does_not_change_user_cron(self):
        r = inspect_cron("0 9 * * *", [{"name": "空档", "cron": "0 15 * * *"}], self.now)
        self.assertEqual(r["cron"], "0 9 * * *")
        self.assertEqual(r["near_runs"], 0)
        self.assertIn("没有其他定时任务", r["summary"])

    def test_density_rejects_bad_cron(self):
        with self.assertRaises(ValueError):
            inspect_cron("坏掉的 cron", [], self.now)


if __name__ == "__main__":
    unittest.main()
