"""运行中也能调定义和检查：状态不被重置、验收脚本按新规则重写、有修订记录，
但验收/复核窗口与已归档仍然挡着。"""

import json
import tempfile
import unittest
from pathlib import Path

from autoloop.goal_v3.service import GoalV3Service


def _check(cid, cmd, target="退出码 0"):
    return {"id": cid, "type": "command", "cmd": cmd, "target": target,
            "dependsOn": []}


class TestEditRunningGoal(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="edit-run-"))
        self.work = self.tmp / "w"
        self.work.mkdir()
        self.svc = GoalV3Service(self.tmp / "goals", {}, "fake", timeout=30)
        self.svc.create({
            "id": "g1", "title": "原目标", "outcome": "产出报告",
            "cwd": str(self.work), "checks": [_check("C1", "true")],
        })

    def _force(self, **kw):
        raw = self.svc.store.load("g1")
        raw.update(kw)
        self.svc.store.save_goal(raw)
        return raw

    def _body(self, **over):
        body = {"title": "原目标", "outcome": "产出报告", "cwd": str(self.work),
                "checks": [_check("C1", "true")], "autoArchive": False}
        body.update(over)
        return body

    def test_running_goal_can_be_edited(self):
        self._force(status="running", run_no=1)
        r = self.svc.save("g1", self._body(title="调整后的目标"))
        g = r["goal"]
        self.assertEqual(g["status"], "running", "运行中的目标被改成了待执行")
        self.assertEqual(g["title"], "调整后的目标")
        self.assertEqual(len(g["revisions"]), 1)
        self.assertIn("目标名称", g["revisions"][0]["fields"])
        self.assertEqual(g["revisions"][0]["status"], "running")

    def _make_runs(self, run_no=1):
        """造出“这一轮已经开始”的落盘：run 目录 + 本轮快照。"""
        snap = self.svc.store.snapshot_path("g1", run_no)
        snap.parent.mkdir(parents=True, exist_ok=True)
        snap.write_text(json.dumps({"checks": [_check("C1", "true")]},
                                   ensure_ascii=False), encoding="utf-8")
        return snap

    def test_verify_script_rewritten_for_current_run(self):
        self._force(status="running", run_no=1)
        self._make_runs()
        self.svc.save("g1", self._body(checks=[
            _check("C1", "true"), _check("C2", "fake-cmd-new-rule"),
        ]))
        script = self.svc.store.verify_path("g1", 1).read_text(encoding="utf-8")
        self.assertIn("fake-cmd-new-rule", script, "本轮验收脚本没按新检查重写")
        snap = json.loads(self.svc.store.snapshot_path("g1", 1).read_text(encoding="utf-8"))
        self.assertEqual(len(snap["checks"]), 2, "本轮快照里的检查没跟着更新")
        self.assertIn("adjusted_at", snap)

    def test_first_edit_after_first_run_goes_back_to_ready(self):
        self._force(status="not_met", run_no=1)
        r = self.svc.save("g1", self._body(outcome="换了口径"))
        self.assertEqual(r["goal"]["status"], "ready",
                         "跑过一轮的目标改完应当能再次开始执行")
        self.assertIn("目标说明", r["goal"]["revisions"][0]["fields"])

    def test_edit_after_run_clears_runs(self):
        """非执行中改口径：旧轮次整段清掉，run_no 归零（0.22.12 起不再开副本）。"""
        self._force(status="awaiting_user", run_no=2)
        self.svc.store.save_run("g1", 1, {"run": 1, "status": "done"})
        self.svc.store.save_run("g1", 2, {"run": 2, "status": "done"})
        r = self.svc.save("g1", self._body(outcome="换了口径"))
        self.assertEqual(r["cleared_runs"], 2)
        self.assertEqual(r["goal"]["id"], "g1")
        self.assertEqual(r["goal"]["run_no"], 0)
        self.assertEqual(r["goal"]["status"], "ready")
        self.assertEqual(self.svc.store.list_runs("g1"), [])

    def test_running_edit_keeps_runs(self):
        """执行中改定义不能清轮次，否则正在跑的那一轮会被删掉。"""
        self._force(status="running", run_no=1)
        self.svc.store.save_run("g1", 1, {"run": 1, "status": "running"})
        r = self.svc.save("g1", self._body(outcome="执行中换口径"))
        self.assertEqual(r["cleared_runs"], 0)
        self.assertEqual(r["goal"]["run_no"], 1)
        self.assertEqual(r["goal"]["status"], "running")
        self.assertEqual(len(self.svc.store.list_runs("g1")), 1)

    def test_no_change_keeps_runs(self):
        """没有任何字段变化时不清轮次。"""
        self._force(status="awaiting_user", run_no=1)
        self.svc.store.save_run("g1", 1, {"run": 1, "status": "done"})
        r = self.svc.save("g1", self._body())
        self.assertEqual(r["cleared_runs"], 0)
        self.assertEqual(len(self.svc.store.list_runs("g1")), 1)

    def test_verifying_window_is_blocked(self):
        self._force(status="verifying", run_no=1)
        with self.assertRaises(ValueError) as ctx:
            self.svc.save("g1", self._body(title="改不动"))
        self.assertIn("验收", str(ctx.exception))

    def test_reviewing_window_is_blocked(self):
        self._force(status="reviewing", run_no=2)
        with self.assertRaises(ValueError):
            self.svc.save("g1", self._body(title="改不动"))

    def test_archived_goal_is_blocked(self):
        self._force(status="archived", run_no=1)
        with self.assertRaises(ValueError) as ctx:
            self.svc.save("g1", self._body(title="改不动"))
        self.assertIn("归档", str(ctx.exception))

    def test_no_change_records_no_revision(self):
        self._force(status="running", run_no=1)
        r = self.svc.save("g1", self._body())
        self.assertEqual(r["goal"].get("revisions") or [], [],
                         "没改动不该记修订")

    def test_bad_new_rule_keeps_old_script(self):
        """新检查生成不了脚本时整次保存失败，不能留下半截状态。"""
        self._force(status="running", run_no=1)
        self._make_runs()
        with self.assertRaises(ValueError):
            self.svc.save("g1", self._body(checks=[
                _check("C1", "true"), _check("C1", "false"),   # 编号重复
            ]))
        self.svc.store.load("g1")
        self.assertEqual(self.svc.store.load("g1")["title"], "原目标")


if __name__ == "__main__":
    unittest.main()


class TestAdjustEntryOnFailureStates(unittest.TestCase):
    """跑到 not_met / failed 之后也要有「调整定义」入口（原来只有重跑按钮）。"""

    def test_not_met_actions_offer_adjust(self):
        tpl = (Path(__file__).resolve().parents[1] / "autoloop" / "templates"
               / "goal_v3.html").read_text(encoding="utf-8")
        line = [l for l in tpl.splitlines()
                if "g.status==='not_met'||g.status==='failed'" in l and "return back" in l]
        self.assertTrue(line, "找不到 not_met/failed 的按钮行")
        self.assertIn("adjBtn", line[0], "not_met/failed 没挂「调整定义」")
