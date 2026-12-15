"""服务重启后，上一进程留在「执行中/验收中/复核中」的目标要自愈成失败，
不能永久卡在转圈状态；正常收尾的目标不受影响。"""

import json
import tempfile
import unittest
from pathlib import Path

from autoloop.goal_v3.service import GoalV3Service


def _check(cid="C1", cmd="echo ok"):
    return {"id": cid, "type": "command", "cmd": cmd, "target": "退出码 0",
            "dependsOn": []}


class TestReapOrphanRuns(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="reap-"))
        self.work = self.tmp / "w"
        self.work.mkdir()

    def _service(self):
        return GoalV3Service(self.tmp / "goals", {}, "fake", timeout=30)

    def _make_running(self):
        svc = self._service()
        svc.create({"id": "g1", "title": "中断的", "outcome": "跑一轮就断",
                    "cwd": str(self.work), "checks": [_check()]})
        raw = svc.store.load("g1")
        raw["status"] = "running"
        raw["run_no"] = 1
        svc.store.save_goal(raw)
        svc.store.save_run("g1", 1, {"run": 1, "status": "running", "error": "",
                                     "started_at": "", "ended_at": "", "process": []})

    def test_running_goal_becomes_failed_after_restart(self):
        self._make_running()
        svc = self._service()  # 等价于新进程启动
        goal = svc.store.load("g1")
        self.assertEqual(goal["status"], "failed")
        run = svc.store.read_run("g1", 1)
        self.assertEqual(run["status"], "failed")
        self.assertIn("服务重启", run["error"])
        self.assertTrue(run["ended_at"])

    def test_finished_goal_kept(self):
        svc = self._service()
        svc.create({"id": "g2", "title": "正常的", "outcome": "已经验收完",
                    "cwd": str(self.work), "checks": [_check()]})
        raw = svc.store.load("g2")
        raw["status"] = "awaiting_user"
        svc.store.save_goal(raw)
        goal = self._service().store.load("g2")
        self.assertEqual(goal["status"], "awaiting_user")


if __name__ == "__main__":
    unittest.main()
