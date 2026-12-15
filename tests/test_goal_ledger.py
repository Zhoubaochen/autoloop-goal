"""行动台账的口径测试：栏位映射、空置周数、两个写入方、改删边界。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from autoloop.goal_v3 import ledger


class LedgerTest(unittest.TestCase):
    def _goal(self, cwd: str) -> dict:
        return {"id": "g1", "cwd": cwd}

    def test_week_snaps_to_monday_and_idle_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            goal = self._goal(tmp)
            path = Path(tmp) / "ledger.json"
            added = ledger.add(goal, path, {
                "week": "2026-12-09", "action": "改巡检脚本", "kr": "C1",
                "status": "planned",
            }, "2027-01-04T09:00:00")
            self.assertEqual(added["week"], "2026-12-07")
            data = ledger.collect(goal, path, "2027-01-04T09:00:00")
            # 12-07 到 01-04 共 4 周，没有证据就一直累积
            self.assertEqual(data["entries"][0]["idle_weeks"], 4)

            ledger.patch(path, added["id"], {"evidence": "日报连续 6 天有数"}, "2027-01-04T09:00:00")
            data = ledger.collect(goal, path, "2027-01-04T09:00:00")
            self.assertEqual(data["entries"][0]["idle_weeks"], 0)

    def test_old_fields_still_map(self):
        with tempfile.TemporaryDirectory() as tmp:
            goal = self._goal(tmp)
            path = Path(tmp) / "ledger.json"
            path.write_text(json.dumps({"seq": 1, "entries": [{
                "id": "h1", "at": "2026-12-07T10:00", "kr": "C2",
                "did": "按接口聚合 ERROR", "status": "doing",
                "result": "10.4 条/天", "next": "卡在 SRE", "actor": "我",
            }]}, ensure_ascii=False), encoding="utf-8")
            row = ledger.collect(goal, path, "2026-12-14T09:00:00")["entries"][0]
            self.assertEqual(row["action"], "按接口聚合 ERROR")
            self.assertEqual(row["evidence"], "10.4 条/天")
            self.assertEqual(row["blocker"], "卡在 SRE")
            self.assertEqual(row["owner"], "我")
            self.assertEqual(row["week"], "2026-12-07")

    def test_agent_appends_and_human_cannot_patch_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            goal = self._goal(tmp)
            path = Path(tmp) / "ledger.json"
            Path(tmp, ledger.AGENT_FILE).write_text(
                '{"week":"2026-12-07","kr":"C1","action":"扫描磁盘","status":"done","evidence":"0.2%"}\n'
                'broken line\n'
                '{"week":"2026-12-07","kr":"C2","action":"核对口径","status":"doing"}\n',
                encoding="utf-8",
            )
            data = ledger.collect(goal, path, "2026-12-14T09:00:00")
            self.assertEqual(data["counts"]["agent"], 2)
            self.assertTrue(data["agent_file_exists"])
            self.assertEqual(data["entries"][0]["owner"], "Agent")
            with self.assertRaises(KeyError):
                ledger.patch(path, data["entries"][0]["id"], {"status": "done"})

    def test_counts_and_weeks(self):
        with tempfile.TemporaryDirectory() as tmp:
            goal = self._goal(tmp)
            path = Path(tmp) / "ledger.json"
            for body in (
                {"week": "2026-12-07", "action": "a", "status": "doing", "evidence": "x"},
                {"week": "2026-12-07", "action": "b", "status": "done"},
                {"week": "2026-11-30", "action": "c", "status": "blocked"},
            ):
                ledger.add(goal, path, body, "2026-12-14T09:00:00")
            data = ledger.collect(goal, path, "2026-12-14T09:00:00")
            self.assertEqual(data["counts"]["total"], 3)
            self.assertEqual(data["counts"]["planned"], 0)
            self.assertEqual(data["counts"]["idle"], 2)
            self.assertEqual([w["week"] for w in data["weeks"]], ["2026-12-07", "2026-11-30"])
            with self.assertRaises(KeyError):
                ledger.remove(path, "nope")


if __name__ == "__main__":
    unittest.main()
