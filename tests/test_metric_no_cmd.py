"""指标型 KR 可以没有命令：数据来自事项台账，不走命令验收。

这条口径来自真实用法：目标「提升告警有效性」的 KR 是「有效告警 90%」「每月告警不超过 50 个」，
这两个值只能从台账里按周期算出来，没有命令可跑。旧校验把「检查命令不能为空」一刀切，
导致这类目标根本建不出来。
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop.goal_v3 import verifier
from autoloop.goal_v3.service import GoalV3Service
from autoloop.goal_v3.store import GoalStore


class MetricWithoutCmdTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_metric_may_omit_cmd(self):
        checks = GoalStore.normalise_checks([
            {"id": "C1", "type": "metric", "target": ">= 90", "unit": "%",
             "description": "有效告警占比"},
        ])
        self.assertEqual(checks[0]["cmd"], "")
        self.assertEqual(checks[0]["target"], ">= 90")

    def test_command_and_file_still_need_cmd(self):
        for kind in ("command", "file"):
            with self.subTest(kind=kind):
                with self.assertRaises(ValueError) as ctx:
                    GoalStore.normalise_checks([
                        {"id": "C1", "type": kind, "target": ">= 1"},
                    ])
                self.assertIn("检查命令不能为空", str(ctx.exception))
                with self.assertRaises(ValueError):
                    verifier._normalise_checks([
                        {"id": "C1", "type": kind, "target": ">= 1"},
                    ])

    def test_service_creates_goal_with_ledger_only_metric(self):
        svc = GoalV3Service(self.home / "goal_v3")
        payload = svc.create({
            "id": "alarm-quality",
            "title": "提升告警有效性",
            "outcome": "真问题占比上去、噪声降下来",
            "cwd": str(self.home),
            "checks": [{"id": "C1", "type": "metric", "target": ">= 90", "unit": "%"}],
        })
        goal = payload["goal"]
        self.assertEqual(goal["checks"][0]["cmd"], "")

    def test_generated_script_skips_ledger_metric(self):
        """生成的验收脚本要把这类指标标成 skipped，并在 reason 里说清为什么。"""
        script = verifier.generate_verify_script(
            [{"id": "C1", "type": "metric", "target": ">= 90", "description": "有效告警占比"}],
            str(self.home),
        )
        path = self.home / "verify.py"
        path.write_text(script, encoding="utf-8")
        out = subprocess.run([sys.executable, str(path)], cwd=str(self.home),
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        evidence = json.loads((self.home / "evidence.json").read_text(encoding="utf-8"))
        row = evidence["checks"][0]
        self.assertEqual(row["status"], "skipped")
        self.assertTrue(row.get("pending_source"))
        self.assertIn("事项台账", row["observed"])
        self.assertIn("事项台账", evidence["reason"])
        # 台账型指标不参与命令验收，不能因此被判成「目标已达成」
        self.assertEqual(evidence["verdict"], "not_met")


if __name__ == "__main__":
    unittest.main()
