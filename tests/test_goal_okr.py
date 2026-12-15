"""OKR 一页纸的口径测试：数值解析、目标比较、跟进规则、两种导出。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from autoloop.goal_v3 import okr
from autoloop.goal_v3.store import GoalStore


def _write_run(store: GoalStore, goal_id: str, n: int, checks: list[dict], started: str) -> None:
    store.save_run(goal_id, n, {
        "run": n, "status": "executed", "started_at": started,
        "verify": {"verdict": "not_met", "checks": checks},
    })


class OkrTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = GoalStore(Path(self.tmp.name))
        self.goal = self.store.create_definition({
            "id": "g1", "title": "把告警压下来",
            "outcome": "噪音降下来、质量稳得住",
            "cwd": self.tmp.name,
            "checks": [
                {"id": "C1", "type": "metric", "cmd": "echo 62", "target": "<= 50",
                 "description": "告警数", "unit": "条/天", "guardrail": "不许调宽阈值"},
                {"id": "C2", "type": "metric", "cmd": "echo 90", "target": "<= 95",
                 "description": "覆盖率", "unit": "%"},
                {"id": "C3", "type": "command", "cmd": "test -f runbook.md",
                 "target": "退出码 0", "description": "runbook 到位"},
            ],
        })

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_num_reads_observed_value_not_target(self) -> None:
        self.assertEqual(okr._num("62 · 条件 <= 50"), 62)
        self.assertEqual(okr._num("退回码 3"), 3)
        self.assertIsNone(okr._num("没有数字"))

    def test_build_marks_fail_streak_and_keeps_guardrail(self) -> None:
        for n in (1, 2, 3):
            _write_run(self.store, "g1", n, [
                {"id": "C1", "status": "fail", "observed": "62 · 条件 <= 50"},
                {"id": "C2", "status": "pass", "observed": "90 · 条件 <= 95"},
                {"id": "C3", "status": "pass", "observed": "退出码 0"},
            ], f"2027-01-0{n+1}T09:00:00+08:00")
        model = okr.build(self.store, self.goal, "2027-01-05T10:00:00+08:00")

        self.assertEqual(model["summary"]["kr_total"], 2)
        self.assertEqual(model["summary"]["kr_fail"], 1)
        self.assertEqual(model["summary"]["need_follow"], 1)
        self.assertEqual(model["krs"][0]["guardrail"], "不许调宽阈值")
        self.assertEqual(model["krs"][0]["months"], {"2027-01": 62})
        self.assertEqual(model["follow_ups"][0]["level"], "bad")
        self.assertIn("连续 3 次", model["follow_ups"][0]["reason"])
        self.assertTrue(model["follow_ups"][0]["reason_en"])
        self.assertEqual(model["evidence"][0]["status"], "pass")

    def test_metric_without_numbers_is_nodata(self) -> None:
        model = okr.build(self.store, self.goal, "2027-01-05T10:00:00+08:00")
        self.assertEqual(model["summary"]["kr_nodata"], 2)
        self.assertTrue(all(f["level"] == "warn" for f in model["follow_ups"]))

    def test_renders_markdown_and_csv(self) -> None:
        _write_run(self.store, "g1", 1, [
            {"id": "C1", "status": "fail", "observed": "62 · 条件 <= 50"},
            {"id": "C2", "status": "pass", "observed": "90 · 条件 <= 95"},
            {"id": "C3", "status": "fail", "observed": "runbook.md 不存在"},
        ], "2027-01-02T09:00:00+08:00")
        model = okr.build(self.store, self.goal, "2027-01-05T10:00:00+08:00")
        md = okr.render_markdown(model)
        self.assertIn("## O｜目标", md)
        self.assertIn("## KR｜2 条关键结果", md)
        self.assertIn("`echo 62`", md)
        csv_text = okr.render_csv(model)
        rows = [r for r in csv_text.splitlines() if r]
        self.assertEqual(len(rows), 4)  # 表头 + 2 KR + 1 证据
        self.assertTrue(rows[0].startswith("KR,指标"))
        self.assertEqual(json.loads(json.dumps(model["summary"]))["kr_total"], 2)


if __name__ == "__main__":
    unittest.main()
