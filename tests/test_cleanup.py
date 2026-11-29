"""执行记录保留期：30 天前的任务/卡片/事件与响应文件要被清掉，新的不能动。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop import clock  # noqa: E402
from autoloop.config import Config, cleanup_old  # noqa: E402
from autoloop.hub import Hub  # noqa: E402
from autoloop.store import Store  # noqa: E402


def old_ts(days=40):
    return (clock.now() - timedelta(days=days)).isoformat(timespec="milliseconds")


class TestCleanup(unittest.TestCase):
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

    # ---------- SQLite 层 ----------
    def test_purge_job_with_later_updates(self):
        """30 天前创建、后来又改过状态的任务也要清（不能只看记录时间）。"""
        st = Store(self.home / "autoloop.db")
        try:
            st.append("job", {"id": "old", "ts": old_ts(40), "created": old_ts(40)})
            st.append("job", {"id": "old", "ts": clock.now_iso(), "created": old_ts(40),
                              "status": "done"})           # 今天更新过
            st.append("card", {"id": "c1", "job_id": "old", "ts": clock.now_iso(),
                               "created": clock.now_iso()})
            st.append("job", {"id": "new", "ts": clock.now_iso(),
                              "created": clock.now_iso()})
            cutoff = (clock.now() - timedelta(days=30)).isoformat(timespec="milliseconds")
            # 用 cleanup 的判定逻辑：整链按创建时间
            from autoloop.config import _purge_by_created
            self.assertEqual(_purge_by_created(st, cutoff), 3,
                             "旧任务 + 它的卡片应一起删，新任务不能动")
            left = [f["payload"].get("id") for f in st.all_facts()]
            self.assertEqual(left, ["new"])
        finally:
            st.close()

    def test_chain_with_new_round_is_kept(self):
        """链上还有新的一轮，整条链都不清（否则详情里的调用链会断）。"""
        st = Store(self.home / "autoloop.db")
        try:
            st.append("job", {"id": "root", "ts": old_ts(40), "created": old_ts(40)})
            st.append("job", {"id": "r2", "ts": clock.now_iso(), "created": clock.now_iso(),
                              "root_id": "root"})
            cutoff = (clock.now() - timedelta(days=30)).isoformat(timespec="milliseconds")
            from autoloop.config import _purge_by_created
            self.assertEqual(_purge_by_created(st, cutoff), 0, "链还在用，不能清")
        finally:
            st.close()

    def test_purge_before_keeps_new(self):
        st = Store(self.home / "autoloop.db")
        try:
            st.append("job", {"id": "old", "ts": old_ts(40)})
            st.append("job", {"id": "new", "ts": clock.now_iso()})
            cutoff = (clock.now() - timedelta(days=30)).isoformat(timespec="milliseconds")
            self.assertEqual(st.purge_before(cutoff), 1)
            ids = [f["payload"].get("id") for f in st.all_facts()]
            self.assertEqual(ids, ["new"], "只该删 40 天前那条")
        finally:
            st.close()

    # ---------- 清理函数 ----------
    def test_cleanup_removes_old_facts_and_files(self):
        st = Store(self.home / "autoloop.db")
        st.append("job", {"id": "old", "ts": old_ts(45), "created": old_ts(45)})
        st.append("job", {"id": "new", "ts": clock.now_iso(), "created": clock.now_iso()})
        st.close()

        old_file = self.home / "state" / "responses" / "old.txt"
        new_file = self.home / "state" / "responses" / "new.txt"
        old_file.parent.mkdir(parents=True, exist_ok=True)
        old_file.write_text("旧响应", encoding="utf-8")
        new_file.write_text("新响应", encoding="utf-8")
        old_ago = time.time() - 45 * 86400
        os.utime(old_file, (old_ago, old_ago))

        out = cleanup_old(self.home, 30)
        self.assertEqual(out["facts"], 1)
        self.assertEqual(out["files"], 1)
        self.assertFalse(old_file.exists(), "旧响应文件没删")
        self.assertTrue(new_file.exists(), "新响应文件被误删")
        st2 = Store(self.home / "autoloop.db")
        try:
            self.assertEqual([f["payload"]["id"] for f in st2.all_facts()], ["new"])
        finally:
            st2.close()

    def test_zero_days_disables(self):
        st = Store(self.home / "autoloop.db")
        st.append("job", {"id": "old", "ts": old_ts(999)})
        st.close()
        out = cleanup_old(self.home, 0)
        self.assertEqual(out["facts"], 0)
        st2 = Store(self.home / "autoloop.db")
        try:
            self.assertEqual(len(st2.all_facts()), 1, "配 0 应该一条都不清")
        finally:
            st2.close()

    def test_no_db_is_fine(self):
        out = cleanup_old(self.home, 30)
        self.assertEqual(out["facts"], 0)

    # ---------- 启动即清理 ----------
    def test_hub_startup_cleans_old_jobs(self):
        st = Store(self.home / "autoloop.db")
        st.append("event", {"id": "ev_old", "ts": old_ts(40), "created": old_ts(40)})
        st.append("job", {"id": "job_old", "ts": old_ts(40), "rule": "demo",
                          "status": "done", "created": old_ts(40)})
        st.append("job", {"id": "job_new", "ts": clock.now_iso(), "rule": "demo",
                          "status": "done", "created": clock.now_iso()})
        st.close()

        cfg = Config(agents={}, notify=[], env={})
        hub = Hub(cfg, self.home)
        try:
            ids = sorted(hub.kernel.jobs.keys())
            self.assertIn("job_new", ids)
            self.assertNotIn("job_old", ids, "启动时没清掉 30 天前的执行记录")
        finally:
            hub.store.close()

    def test_retention_config(self):
        (self.home / "config.json").write_text(
            json.dumps({"agents": {}, "retentionDays": 7}), encoding="utf-8")
        cfg = Config.load(self.home / "config.json")
        self.assertEqual(cfg.retention_days, 7)
        (self.home / "config.json").write_text("{}", encoding="utf-8")
        self.assertEqual(Config.load(self.home / "config.json").retention_days, 30)


if __name__ == "__main__":
    unittest.main(verbosity=2)
