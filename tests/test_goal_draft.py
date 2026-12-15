"""Agent 起草 OKR / 台账的边界：字段校验、原地应用、跑过的目标改口径后清空旧轮次。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop.goal_v3.service import GoalV3Service  # noqa: E402


class DraftTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.svc = GoalV3Service(self.tmp / "goals", {}, "fake", timeout=30)
        self.svc.store.create_definition({
            "id": "d1", "title": "把告警压下来", "outcome": "老说明", "cwd": str(self.tmp),
            "checks": [
                {"id": "C1", "type": "metric", "cmd": "echo 12", "target": "<= 9",
                 "unit": "条/天", "guardrail": "旧护栏", "description": "日均告警"},
                {"id": "C4", "type": "command", "cmd": "true", "target": "退出码 0",
                 "description": "机制落地"},
            ],
        })

    def test_apply_in_place(self):
        r = self.svc.apply_okr_draft("d1", {"draft": {
            "outcome": "机制替代救火",
            "krs": [{"id": "C1", "title": "日均 ERROR 条数", "target": "<= 8",
                     "unit": "条/天", "guardrail": "不许调宽阈值"}],
        }})
        self.assertFalse(r["forked"])
        self.assertEqual(r["goal"]["id"], "d1")
        self.assertEqual(r["goal"]["outcome"], "机制替代救火")
        c1 = [c for c in r["goal"]["checks"] if c["id"] == "C1"][0]
        self.assertEqual((c1["description"], c1["target"], c1["guardrail"]),
                         ("日均 ERROR 条数", "<= 8", "不许调宽阈值"))
        # 非指标类检查不被草稿改动
        c4 = [c for c in r["goal"]["checks"] if c["id"] == "C4"][0]
        self.assertEqual(c4["description"], "机制落地")

    def test_apply_after_run_clears_old_runs(self):
        goal = self.svc.store.load("d1")
        goal["run_no"] = 2
        goal["status"] = "awaiting_user"
        self.svc.store.save_goal(goal)
        self.svc.store.save_run("d1", 1, {"run": 1, "status": "done", "verify": {"verdict": "met"}})
        self.svc.store.save_run("d1", 2, {"run": 2, "status": "done", "verify": {"verdict": "met"}})
        r = self.svc.apply_okr_draft("d1", {"draft": {
            "outcome": "新说明",
            "krs": [{"id": "C1", "title": "日均 ERROR", "target": "<= 7",
                     "unit": "条/天", "guardrail": "别调阈值"}],
        }})
        # 不再开副本：原 id 就地改
        self.assertFalse(r["forked"])
        self.assertEqual(r["goal"]["id"], "d1")
        self.assertEqual(r["cleared_runs"], 2)
        self.assertEqual(r["goal"]["run_no"], 0)
        self.assertEqual(r["goal"]["status"], "ready")
        self.assertEqual(self.svc.store.list_runs("d1"), [], "旧轮次目录没被清掉")
        self.assertEqual(r["goal"]["outcome"], "新说明")
        self.assertEqual([c["target"] for c in r["goal"]["checks"] if c["id"] == "C1"], ["<= 7"])
        # 修订记录保留，能看出当时是按哪一轮改的
        self.assertEqual(r["goal"]["revisions"][-1]["fields"], ["目标说明", "检查规则"])

    def test_bad_ids_and_targets_rejected(self):
        with self.assertRaises(ValueError):
            self.svc._validate_okr_draft({"krs": [{"id": "C9", "title": "x"}]},
                                         self.svc.store.load("d1"))
        with self.assertRaises(ValueError):
            self.svc._validate_okr_draft(
                {"krs": [{"id": "C1", "title": "x", "target": "低于 9"}]},
                self.svc.store.load("d1"))
        with self.assertRaises(ValueError):
            self.svc._validate_okr_draft({"krs": []}, self.svc.store.load("d1"))

    def test_ledger_draft_trims_and_requires_action(self):
        out = self.svc._validate_ledger_draft({"actions": [
            {"action": "  拆告警源  ", "kr": "C1", "hypothesis": "两周 12→9", "owner": "待指派"},
            {"action": "", "kr": "C1"},
        ]})
        self.assertEqual(len(out["actions"]), 1)
        self.assertEqual(out["actions"][0]["action"], "拆告警源")
        self.assertEqual(out["actions"][0]["hypothesis"], "两周 12→9")
        with self.assertRaises(ValueError):
            self.svc._validate_ledger_draft({"actions": []})


if __name__ == "__main__":
    unittest.main()
