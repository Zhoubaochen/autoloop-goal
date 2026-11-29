"""定时任务备份/恢复：自动备份（每次启动一份）+ 导出导入的规则层行为。"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop.config import (Config, BACKUP_KEEP, backup_rules, backup_state,  # noqa: E402
                            backups_dir)
from autoloop.hub import Hub  # noqa: E402
from autoloop.store import Store  # noqa: E402


class TestBackup(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self._old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old
        self._tmp.cleanup()

    def write_rules(self, n=1):
        rules = [{"name": f"r{i}", "when": {"cron": "0 9 * * *"}, "prompt": f"p{i}"}
                 for i in range(n)]
        (self.home / "rules.json").write_text(
            json.dumps({"rules": rules}, ensure_ascii=False), encoding="utf-8")
        return rules

    def test_backup_copies_rules(self):
        rules = self.write_rules()
        p = backup_rules(self.home, reason="startup")
        self.assertIsNotNone(p)
        self.assertTrue(p.exists(), "备份文件没生成")
        self.assertEqual(json.loads(p.read_text(encoding="utf-8"))["rules"], rules)
        self.assertIn("startup", p.name, "备份文件名要能看出是什么触发")

    def test_no_rules_no_backup(self):
        """还没建过规则时不该产生空备份，否则备份目录全是噪音。"""
        self.assertIsNone(backup_rules(self.home))
        self.assertFalse(backups_dir(self.home).exists())

    def test_keep_limit(self):
        """备份堆太多会占满磁盘：只留最近 30 份。"""
        self.write_rules()
        bdir = backups_dir(self.home)
        bdir.mkdir(parents=True, exist_ok=True)
        for i in range(40):
            (bdir / f"rules-20260101-00{i:04d}-auto.json").write_text("{}", encoding="utf-8")
        backup_rules(self.home, keep=BACKUP_KEEP)
        left = list(bdir.glob("rules-*.json"))
        self.assertEqual(len(left), BACKUP_KEEP, f"应只留 {BACKUP_KEEP} 份，实际 {len(left)}")
        # 保住的是最新的
        names = sorted(p.name for p in left)
        self.assertIn("rules-20260101-000039-auto.json", names, "最新的备份被删掉了")
        self.assertNotIn("rules-20260101-000000-auto.json", names, "最旧的备份没被清理")

    def test_hub_startup_backs_up(self):
        """每次启动 hub 都自动备份一次 —— 这是用户要的「重启后自动备份」。"""
        self.write_rules()
        cfg = Config(agents={}, notify=[], env={})
        hub = Hub(cfg, self.home)
        try:
            files = list(backups_dir(self.home).glob("rules-*-startup.json"))
            self.assertEqual(len(files), 1, f"启动后应有 1 份 startup 备份，实际 {files}")
        finally:
            hub.store.close()

    def test_state_backup_contains_goal_and_task(self):
        """目标不在 rules.json 里，必须从 SQLite 备份里拿回来。"""
        store = Store(self.home / "autoloop.db")
        try:
            store.append("goal", {"id": "g1", "name": "备份目标", "status": "running"})
            store.append("task", {"id": "t1", "goal_id": "g1", "title": "备份任务",
                                  "status": "queued"})
            p = backup_state(self.home, store, reason="startup")
        finally:
            store.close()
        self.assertIsNotNone(p)
        self.assertTrue(p.exists(), "目标状态备份没生成")
        conn = sqlite3.connect(str(p))
        try:
            goals = conn.execute(
                "SELECT payload FROM facts WHERE kind='goal'").fetchall()
            tasks = conn.execute(
                "SELECT payload FROM facts WHERE kind='task'").fetchall()
        finally:
            conn.close()
        self.assertEqual(len(goals), 1)
        self.assertEqual(len(tasks), 1)
        self.assertIn("备份目标", goals[0][0])
        self.assertIn("备份任务", tasks[0][0])

    def test_no_goal_no_state_backup(self):
        store = Store(self.home / "autoloop.db")
        try:
            self.assertIsNone(backup_state(self.home, store))
        finally:
            store.close()

    def test_hub_startup_backs_up_goal(self):
        """重启启动时，备份目录里要同时有规则备份和目标状态备份。"""
        self.write_rules()
        store = Store(self.home / "autoloop.db")
        store.append("goal", {"id": "g-start", "name": "重启前目标",
                              "status": "paused"})
        store.close()
        cfg = Config(agents={}, notify=[], env={})
        hub = Hub(cfg, self.home)
        try:
            rules = list(backups_dir(self.home).glob("rules-*-startup.json"))
            states = list(backups_dir(self.home).glob("state-*-startup.db"))
            self.assertEqual(len(rules), 1, f"规则 backup 数量不对：{rules}")
            self.assertEqual(len(states), 1, f"状态 backup 数量不对：{states}")
            conn = sqlite3.connect(str(states[0]))
            try:
                row = conn.execute(
                    "SELECT payload FROM facts WHERE kind='goal'").fetchone()
            finally:
                conn.close()
            self.assertIsNotNone(row)
            self.assertIn("重启前目标", row[0])
        finally:
            hub.store.close()

    def test_corrupt_rules_does_not_block_startup(self):
        """rules.json 坏了也不能因为备份把启动挡住。"""
        (self.home / "rules.json").write_text("{坏掉的 json", encoding="utf-8")
        p = backup_rules(self.home)
        self.assertIsNotNone(p, "坏文件也应能原样备份下来（这本来就是兜底用的）")


if __name__ == "__main__":
    unittest.main(verbosity=2)
