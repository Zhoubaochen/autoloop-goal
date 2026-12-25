"""KR 的趋势：台账按月喂数后，洞察要说清「离目标是近了还是远了」。

判定口径：拿最近两个不同时间的点，比它们到目标的距离；变化量不到目标的 2% 算持平，
避免台账前后两期就差一条也报「趋势」。
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from autoloop.factory import matters  # noqa: E402
from autoloop.goal_v3 import okr  # noqa: E402
from autoloop.goal_v3.store import GoalStore  # noqa: E402

FIELDS = [
    {"name": "时间", "type": "datetime", "required": True},
    {"name": "是否有效告警", "type": "enum", "enum": ["是", "否"]},
]


class TrendTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="okr-trend-"))
        self.root = self.home / "goal_v3" / "g1"
        self.root.mkdir(parents=True)
        matters.register(home=self.home, matter="告警", fields=FIELDS)

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def seed(self, month: str, total: int, good: int):
        for i in range(total):
            matters.append(home=self.home, matter="告警", values={
                "时间": f"{month}-{i + 1:02d}",
                "是否有效告警": "是" if i < good else "否",
            })

    def build(self, target=">= 90"):
        store = GoalStore(self.root)
        goal = {"id": "g1", "title": "提升告警有效性", "period": "2026Q4",
                "deadline": "2026-12-31",
                "checks": [{"id": "k1", "type": "metric", "description": "有效告警占比",
                            "target": target, "unit": "%",
                            "source": {"kind": "matter", "matter": "告警", "agg": "ratio",
                                       "period": "month", "field": "是否有效告警",
                                       "true": "是"}}]}
        return okr.build(store, goal, "2026-12-25T10:00:00+08:00", home=self.home)

    def test_closer(self):
        self.seed("2026-11", 10, 5)    # 50%
        self.seed("2026-12", 10, 8)    # 80%
        kr = self.build()["krs"][0]
        self.assertEqual(kr["status"], "fail")
        self.assertEqual(kr["trend"]["dir"], "closer")
        self.assertIn("更近了", kr["trend"]["text"])
        self.assertIn("closer", kr["follow"]["reason_en"].lower())

    def test_farther(self):
        self.seed("2026-11", 10, 9)    # 90%
        self.seed("2026-12", 10, 6)    # 60%
        kr = self.build()["krs"][0]
        self.assertEqual(kr["trend"]["dir"], "farther")
        self.assertEqual(kr["follow"]["level"], "warn")
        self.assertIn("更远", kr["follow"]["reason"])

    def test_flat_when_change_is_noise(self):
        self.seed("2026-11", 10, 8)    # 80%
        self.seed("2026-12", 10, 8)    # 80%
        kr = self.build()["krs"][0]
        self.assertEqual(kr["trend"]["dir"], "flat")
        self.assertIn("持平", kr["follow"]["reason"] + kr["trend"]["text"])

    def test_upper_bound_target_direction(self):
        """上限型目标（告警数 ≤ 50）：条数变多就是变远，方向要跟着目标符号走。"""
        self.seed("2026-11", 12, 12)
        self.seed("2026-12", 40, 40)
        store = GoalStore(self.root)
        goal = {"id": "g1", "title": "控告警量", "period": "2026Q4",
                "deadline": "2026-12-31",
                "checks": [{"id": "k1", "type": "metric", "description": "每月告警条数",
                            "target": "<= 50", "unit": "条",
                            "source": {"kind": "matter", "matter": "告警", "agg": "count",
                                       "period": "month"}}]}
        kr = okr.build(store, goal, "2026-12-25T10:00:00+08:00", home=self.home)["krs"][0]
        self.assertEqual(kr["trend"]["dir"], "farther")

    def test_single_point_has_no_trend(self):
        self.seed("2026-12", 10, 8)
        kr = self.build()["krs"][0]
        self.assertIsNone(kr["trend"])
        self.assertIn("与目标仍有差距", kr["follow"]["reason"])


if __name__ == "__main__":
    unittest.main()
