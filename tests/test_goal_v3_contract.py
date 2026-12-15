"""契约指纹：只对检查做哈希，用来核对两次归档批的是不是同一张契约。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop.goal_v3.service import GoalV3Service
from autoloop.goal_v3.store import GoalStore


def checks_of(cmd="python3 verify.py", target="退出码 0"):
    return [{"id": "C1", "type": "command", "cmd": cmd, "target": target}]


class ContractFingerprintTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.store = GoalStore(self.tmp / "goal_v3")

    def _create(self, goal_id="g1", checks=None, title="目标一", cwd=None):
        return self.store.create_definition({
            "id": goal_id,
            "title": title,
            "outcome": "验收通过即归档",
            "cwd": str(cwd or self.work),
            "checks": checks or checks_of(),
        })

    def test_same_checks_same_fingerprint(self):
        a = GoalStore.contract_fingerprint(checks_of())
        b = GoalStore.contract_fingerprint(checks_of())
        self.assertEqual(a, b)
        self.assertEqual(len(a), 12)

    def test_fingerprint_stable_across_key_order(self):
        a = GoalStore.contract_fingerprint(checks_of())
        shuffled = [{"target": "退出码 0", "cmd": "python3 verify.py",
                     "type": "command", "id": "C1"}]
        self.assertEqual(a, GoalStore.contract_fingerprint(shuffled))

    def test_description_counts_as_contract(self):
        base = GoalStore.contract_fingerprint(checks_of())
        with_desc = [{"id": "C1", "type": "command", "cmd": "python3 verify.py",
                      "target": "退出码 0", "description": "报告至少 8 页"}]
        self.assertNotEqual(base, GoalStore.contract_fingerprint(with_desc))

    def test_fingerprint_changes_when_check_changes(self):
        base = GoalStore.contract_fingerprint(checks_of())
        self.assertNotEqual(base, GoalStore.contract_fingerprint(checks_of(cmd="python3 other.py")))
        self.assertNotEqual(base, GoalStore.contract_fingerprint(checks_of(target="退出码 0 且报告≥8页")))

    def test_fingerprint_ignores_title_and_cwd(self):
        one = self._create("g1", title="甲", cwd=self.work)
        other_dir = self.tmp / "work2"
        other_dir.mkdir()
        two = self._create("g2", title="乙", cwd=other_dir)
        self.assertEqual(one["contract"], two["contract"])
        self.assertNotEqual(one["snapshot"], two["snapshot"])

    def test_create_persists_contract_in_snapshot_file(self):
        goal = self._create()
        self.assertTrue(goal["contract"])
        data = json.loads(self.store.snapshot_path("g1").read_text(encoding="utf-8"))
        self.assertEqual(data["contract"], goal["contract"])

    def test_approve_pins_contract_in_archive(self):
        svc = GoalV3Service(self.tmp / "goal_v3")
        goal = self._create("g-approve")
        # 造一轮已通过的记录，直接走归档分支
        svc.store.save_run("g-approve", 1, {
            "run": 1, "status": "verified",
            "verify": {"verdict": "met"},
        })
        goal.update({"status": "met", "run_no": 1})
        svc.store.save_goal(goal)
        svc.approve("g-approve")
        saved = svc.store.load("g-approve")
        self.assertEqual(saved["archive"]["contract"], goal["contract"])
        self.assertEqual(saved["status"], "archived")

    def test_payload_backfills_legacy_goal(self):
        goal = self._create()
        goal.pop("contract")
        self.store.save_goal(goal)
        payload = self.store.payload(self.store.load("g1"))
        self.assertEqual(payload["goal"]["contract"], goal.get("contract")
                         or GoalStore.contract_fingerprint(goal["checks"]))
        # 只补返回体，不偷偷写盘
        self.assertNotIn("contract", self.store.load("g1"))


if __name__ == "__main__":
    unittest.main()
