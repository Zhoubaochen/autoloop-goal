"""goal_v3 服务层：定义保存、OKR 一页纸落盘、行动台账增删改、运行环境参数。

这里直接调 service 的方法（不经 HTTP），专门覆盖 webapp 那层测不到的分支：
OKR 附件写盘/复用、台账 patch/remove、summary 的驳回计数、venv 与超时的夹逼。
"""
import json
import tempfile
import unittest
from pathlib import Path

from autoloop.goal_v3.service import GoalV3Service

CHECK = {"id": "C1", "type": "command", "cmd": "echo hi", "target": "exit 0",
         "description": "冒烟通过"}
CHECK2 = {"id": "C2", "type": "metric", "cmd": "python gate.py", "target": ">80",
          "unit": "%", "description": "覆盖率", "guardrail": "不许下降"}


def make_service(root):
    return GoalV3Service(root, agent_cfg={}, agent_name="mock", timeout=60)


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.svc = make_service(self.tmp / "goals")

    def body(self, **kw):
        base = {"id": "g1", "title": "发布质量", "outcome": "稳定发布",
                "cwd": str(self.work), "checks": [CHECK, CHECK2]}
        base.update(kw)
        return base

    def test_create_and_query(self):
        payload = self.svc.create(self.body())
        goal = payload.get("goal", payload)
        self.assertEqual(goal["id"], "g1")
        self.assertEqual(goal["status"], "ready")
        self.assertEqual([g["id"] for g in self.svc.list()], ["g1"])
        summary = self.svc.list()[0]
        self.assertEqual(summary["reject_count"], 0)
        self.assertEqual(summary["verify_verdict"], "")
        self.assertEqual(summary["last_run_at"], "")
        self.assertTrue(summary["contract"])
        detail = self.svc.get("g1")
        self.assertEqual(len(detail["goal"]["checks"]), 2)
        self.assertEqual(self.svc.runs("g1"), [])

    def test_create_errors(self):
        with self.assertRaises(ValueError):
            self.svc.create([1, 2])
        with self.assertRaises(ValueError):
            self.svc.create(self.body(title=""))
        with self.assertRaises(ValueError):
            self.svc.create(self.body(outcome=""))
        with self.assertRaises(ValueError):
            self.svc.create(self.body(cwd="相对路径"))
        with self.assertRaises(ValueError):
            self.svc.create(self.body(checks=[]))
        self.svc.create(self.body())
        with self.assertRaises(ValueError):
            self.svc.create(self.body())          # id 重复

    def test_missing_goal_raises_keyerror(self):
        for call in (lambda: self.svc.get("nope"), lambda: self.svc.runs("nope"),
                     lambda: self.svc.okr("nope"), lambda: self.svc.okr_file("nope", "one-pager.md"),
                     lambda: self.svc.ledger("nope"),
                     lambda: self.svc.ledger_add("nope", {}),
                     lambda: self.svc.ledger_patch("nope", "h1", {}),
                     lambda: self.svc.ledger_remove("nope", "h1")):
            with self.assertRaises(KeyError):
                call()

    def test_okr_page_and_files(self):
        self.svc.create(self.body())
        first = self.svc.okr("g1")
        self.assertIsNone(first["attachment"])
        self.assertTrue(first["krs"])
        saved = self.svc.okr("g1", save=True)
        self.assertIsNotNone(saved["attachment"])
        self.assertEqual(saved["attachment"]["files"], ["okr-tracking.csv", "one-pager.md"])
        again = self.svc.okr("g1")            # 已有附件的分支（不再写盘）
        self.assertIsNotNone(again["attachment"])
        md = self.svc.okr_file("g1", "one-pager.md")
        self.assertTrue(md.is_file())
        self.assertIn("发布质量", md.read_text(encoding="utf-8"))
        csv = self.svc.okr_file("g1", "okr-tracking.csv")
        self.assertTrue(csv.is_file())
        with self.assertRaises(KeyError):
            self.svc.okr_file("g1", "ledger.json")

    def test_ledger_crud(self):
        self.svc.create(self.body())
        found = self.svc.ledger("g1")
        self.assertEqual(found["entries"], [])
        entry = self.svc.ledger_add("g1", {"kr": "C1", "action": "手工发版", "at": "2026-12-15 10:00"})
        self.assertEqual(entry["id"], "h1")
        self.assertEqual(entry["role"], "human")
        e2 = self.svc.ledger_add("g1", {"kr": "C2", "action": "补覆盖率"})
        self.assertTrue(e2["at"])
        patched = self.svc.ledger_patch("g1", "h1", {"action": "手工发版（已核对）"})
        self.assertEqual(patched["action"], "手工发版（已核对）")
        self.assertGreaterEqual(len(self.svc.ledger("g1")["entries"]), 2)
        self.svc.ledger_remove("g1", "h2")
        ids = [e["id"] for e in self.svc.ledger("g1")["entries"]]
        self.assertNotIn("h2", ids)
        with self.assertRaises(KeyError):
            self.svc.ledger_patch("g1", "h99", {})
        with self.assertRaises(KeyError):
            self.svc.ledger_remove("g1", "h99")

    def test_ledger_add_uses_file(self):
        self.svc.create(self.body())
        self.svc.ledger_add("g1", {"kr": "C1", "action": "x"})
        path = Path(self.svc.store.goal_dir("g1")) / "ledger.json"
        self.assertTrue(path.is_file())
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["seq"], 1)
        self.assertEqual(data["entries"][0]["id"], "h1")

    def test_runtime_parameters(self):
        self.assertEqual(self.svc.set_check_timeout(0), 300)         # 0 = 用默认
        self.assertEqual(self.svc.set_check_timeout(3), 5)           # 太小夹到 5s
        self.assertEqual(self.svc.set_check_timeout("600"), 600)
        self.assertEqual(self.svc.check_timeout, 600)
        self.svc.set_python_venv("  ")
        self.assertEqual(self.svc.python_venv, "")
        env = self.svc.check_env()
        self.assertIsInstance(env, dict)
        self.svc.set_python_venv("/不存在/venv")
        self.assertEqual(self.svc.check_env(), self.svc.check_env())   # 幂等、不抛

    def test_summary_counts_rejects(self):
        self.svc.create(self.body())
        gid = "g1"
        run = {"run_no": 1, "status": "rejected", "started_at": "2026-12-01 10:00",
               "review": {"status": "rejected"}}
        self.svc.store.save_run(gid, 1, run)
        run2 = {"run_no": 2, "status": "awaiting_user", "started_at": "2026-12-02 10:00",
                "review": {"status": "rejected"}}
        self.svc.store.save_run(gid, 2, run2)
        summary = self.svc.list()[0]
        self.assertEqual(summary["reject_count"], 2)
        self.assertEqual(summary["last_run_at"], "2026-12-02 10:00")


if __name__ == "__main__":
    unittest.main()
