"""自动归档准入：三道闸（全局开关 / 目录白名单 / 检查类型）与可撤销。

这些用例锁的是「免人工不等于免判断」：任何一条闸放开都要有测试盯着，
尤其不能出现"配了 autoArchive 就把 metric 也自动归档"这种静默扩大权限。
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop.config import Config, normalize_archive_dirs  # noqa: E402
from autoloop.goal_v3.autoarchive import can_auto_archive  # noqa: E402
from autoloop.goal_v3.service import GoalV3Service  # noqa: E402


class AutoArchiveRuleTest(unittest.TestCase):
    """纯函数：不跑 Agent，只判准入。"""

    def goal(self, **kw):
        base = {"id": "g", "cwd": "/data/app", "autoArchive": True,
                "checks": [{"id": "C1", "type": "command", "cmd": "true",
                            "target": "退出码 0"}]}
        base.update(kw)
        return base

    def test_global_off(self):
        ok, why = can_auto_archive(self.goal(), False, ["/data"])
        self.assertFalse(ok)
        self.assertIn("未开启", why)

    def test_goal_not_marked(self):
        ok, why = can_auto_archive(self.goal(autoArchive=False), True, ["/data"])
        self.assertFalse(ok)
        self.assertIn("未勾选", why)

    def test_whitelist_empty(self):
        ok, why = can_auto_archive(self.goal(), True, [])
        self.assertFalse(ok)
        self.assertIn("白名单", why)

    def test_dir_outside_whitelist(self):
        ok, why = can_auto_archive(self.goal(cwd="/data/other"), True, ["/data/app"])
        self.assertFalse(ok)
        self.assertIn("不在白名单", why)

    def test_dir_prefix_is_not_containment(self):
        # /data/app-old 不能因为前缀相同就被当成 /data/app 的子目录
        ok, why = can_auto_archive(self.goal(cwd="/data/app-old"), True, ["/data/app"])
        self.assertFalse(ok)

    def test_metric_never_auto(self):
        ok, why = can_auto_archive(self.goal(checks=[
            {"id": "C1", "type": "file", "cmd": "a.txt", "target": "非空"},
            {"id": "C2", "type": "metric", "cmd": "echo 1", "target": ">= 1"},
        ]), True, ["/data"])
        self.assertFalse(ok)
        self.assertIn("C2", why)

    def test_ok(self):
        ok, why = can_auto_archive(self.goal(checks=[
            {"id": "C1", "type": "file", "cmd": "a.txt", "target": "非空"},
            {"id": "C2", "type": "command", "cmd": "true", "target": "退出码 0"},
        ]), True, ["/data"])
        self.assertTrue(ok)
        self.assertEqual(why, "")

    def test_normalise_dirs_drops_relative(self):
        self.assertEqual(normalize_archive_dirs([" /data/app/ ", "rel/dir", "", "/data/app"]),
                         ["/data/app"])


class AutoArchiveFlowTest(unittest.TestCase):
    """真跑一次：执行 → 验收 → 看归档落在哪。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.work = self.tmp / "work"
        self.work.mkdir()
        (self.work / "out.txt").write_text("ok\n", encoding="utf-8")
        self.root = self.tmp / "goals"
        self.agent = {"use": "command",
                      "command": [sys.executable, "-c", "print('done')"],
                      "timeout": 20}

    def service(self, enabled, dirs):
        return GoalV3Service(self.root, agent_cfg=self.agent, agent_name="fake",
                             timeout=20, auto_archive=enabled, auto_archive_dirs=dirs)

    def run_goal(self, svc, auto=True, extra_checks=None):
        body = {
            "id": "g-auto", "title": "自动归档用例",
            "outcome": "产出 out.txt 且命令退出码为 0",
            "cwd": str(self.work), "autoArchive": auto,
            "checks": [{"id": "C1", "type": "file", "cmd": "out.txt", "target": "非空"},
                       {"id": "C2", "type": "command",
                        "cmd": f"{sys.executable} -c \"raise SystemExit(0)\"",
                        "target": "退出码 0", "dependsOn": ["C1"]}],
        }
        if extra_checks:
            body["checks"] = extra_checks
        svc.create(body)
        svc.start_run("g-auto")
        deadline = time.time() + 10
        while time.time() < deadline:
            if (svc.store.load("g-auto") or {}).get("status") in {"executed", "failed"}:
                break
            time.sleep(0.1)
        else:
            self.fail("执行超时")
        self.assertEqual((svc.store.load("g-auto") or {}).get("status"), "executed")
        svc.start_verify("g-auto")
        deadline = time.time() + 20
        while time.time() < deadline:
            status = (svc.store.load("g-auto") or {}).get("status")
            if status not in {"verifying"}:
                break
            time.sleep(0.1)
        else:
            self.fail("验收超时")
        return svc.store.load("g-auto"), svc.store.read_run("g-auto", 1)

    def test_auto_archive_applied(self):
        svc = self.service(True, [str(self.tmp)])
        goal, run = self.run_goal(svc)
        self.assertEqual(run["verify"]["verdict"], "met")
        self.assertTrue(run["verify"]["auto_archive"]["applied"])
        self.assertEqual(goal["status"], "archived")
        self.assertEqual(goal["archive"]["decided_by"], "auto")
        self.assertTrue(goal.get("archived_at"))
        self.assertEqual(run["review"]["status"], "auto_approved")
        self.assertEqual(run["status"], "archived")

    def test_not_enabled_waits_for_user(self):
        svc = self.service(False, [str(self.tmp)])
        goal, run = self.run_goal(svc)
        self.assertEqual(goal["status"], "awaiting_user")
        self.assertFalse(run["verify"]["auto_archive"]["eligible"])
        self.assertIn("未开启", run["verify"]["auto_archive"]["reason"])

    def test_whitelist_miss_reports_reason(self):
        svc = self.service(True, [str(self.tmp / "elsewhere")])
        goal, run = self.run_goal(svc)
        self.assertEqual(goal["status"], "awaiting_user")
        self.assertIn("不在白名单", run["verify"]["auto_archive"]["reason"])

    def test_goal_without_flag_waits(self):
        svc = self.service(True, [str(self.tmp)])
        goal, run = self.run_goal(svc, auto=False)
        self.assertEqual(goal["status"], "awaiting_user")
        self.assertIn("未勾选", run["verify"]["auto_archive"]["reason"])

    def test_metric_check_blocks(self):
        svc = self.service(True, [str(self.tmp)])
        checks = [
            {"id": "C1", "type": "file", "cmd": "out.txt", "target": "非空"},
            {"id": "C2", "type": "metric",
             "cmd": f"{sys.executable} -c \"print('p95=10ms')\"", "target": "< 120ms"},
        ]
        goal, run = self.run_goal(svc, extra_checks=checks)
        self.assertEqual(run["verify"]["verdict"], "met")
        self.assertEqual(goal["status"], "awaiting_user")
        self.assertIn("metric", run["verify"]["auto_archive"]["reason"])

    def test_auto_archive_can_be_rejected(self):
        svc = self.service(True, [str(self.tmp)])
        goal, _run = self.run_goal(svc)
        self.assertEqual(goal["status"], "archived")
        result = svc.reject("g-auto", {"note": "事后发现没在宽屏复测"})
        self.assertEqual(result["goal"]["status"], "rejected")
        self.assertEqual(result["run"]["review"]["status"], "rejected")

    def test_manual_archive_still_rejects_blank_note(self):
        svc = self.service(False, [str(self.tmp)])
        self.run_goal(svc)
        with self.assertRaises(ValueError):
            svc.reject("g-auto", {})


class ConfigFieldTest(unittest.TestCase):
    def test_config_reads_auto_archive(self):
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "config.json"
        path.write_text(json.dumps({
            "agents": {"a": {"use": "command", "command": ["true"]}},
            "autoArchive": True,
            "autoArchiveDirs": ["/data/app", "relative/x"],
        }), encoding="utf-8")
        cfg = Config.load(path)
        self.assertTrue(cfg.auto_archive)
        self.assertEqual(cfg.auto_archive_dirs, ["/data/app"])

    def test_default_off(self):
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "config.json"
        path.write_text(json.dumps({
            "agents": {"a": {"use": "command", "command": ["true"]}},
        }), encoding="utf-8")
        cfg = Config.load(path)
        self.assertFalse(cfg.auto_archive)
        self.assertEqual(cfg.auto_archive_dirs, [])


if __name__ == "__main__":
    unittest.main()
