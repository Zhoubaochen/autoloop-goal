"""批次3：人改过的地方要留下来，并且下一轮起草能带上。

这条链路是「越跑越准」的唯一来源：
起草（agent 原值）→ 人改 → 批准（最终值）→ 记下差异 → 聚合 → 下一轮起草提示词带上。
"""

from __future__ import annotations

import sys
import unittest
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autoloop.factory import matters  # noqa: E402

FIELDS = [{"name": "级别", "type": "text"},
          {"name": "是否有效告警", "type": "text"},
          {"name": "处理状态", "type": "text"},
          {"name": "时间", "type": "datetime"}]


class DraftFixTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        matters.register(home=self.home, matter="告警", fields=FIELDS)

    def tearDown(self):
        self._tmp.cleanup()

    def _draft(self, **vals):
        base = {"级别": "P1", "是否有效告警": "是", "处理状态": "未处理"}
        base.update(vals)
        return matters.save_draft(home=self.home, matter="告警", values=base, chat="c1")

    def test_commit_records_what_human_changed(self):
        rec = self._draft()
        # 人把「处理状态」改成「已处理」，别的没动
        matters.commit_draft(home=self.home, draft_id=rec["draft_id"],
                             values={**rec["values"], "处理状态": "已处理"}, by="老王")
        stats = matters.fix_stats(home=self.home, matter="告警")
        self.assertEqual(stats["处理状态"]["n"], 1)
        self.assertEqual(stats["处理状态"]["changed"], 1)
        self.assertEqual(stats["处理状态"]["recent"], ["已处理"])
        self.assertEqual(stats["级别"]["changed"], 0, "没改的字段不该被算成改动")

    def test_unchanged_commit_is_counted_but_not_changed(self):
        rec = self._draft()
        matters.commit_draft(home=self.home, draft_id=rec["draft_id"], by="老王")
        stats = matters.fix_stats(home=self.home, matter="告警")
        self.assertEqual(stats["级别"]["n"], 1)
        self.assertEqual(stats["级别"]["changed"], 0)

    def test_hint_needs_two_changes_before_speaking(self):
        for _ in range(2):
            rec = self._draft()
            matters.commit_draft(home=self.home, draft_id=rec["draft_id"],
                                 values={**rec["values"], "处理状态": "已处理"})
        hint = matters.fix_hint(home=self.home, matter="告警")
        self.assertIn("处理状态", hint)
        self.assertIn("已处理", hint)
        self.assertNotIn("级别", hint, "没被改过的字段不该出现在提示里")

    def test_one_change_is_not_a_pattern(self):
        rec = self._draft()
        matters.commit_draft(home=self.home, draft_id=rec["draft_id"],
                             values={**rec["values"], "处理状态": "已处理"})
        self.assertEqual(matters.fix_hint(home=self.home, matter="告警"), "")

    def test_typing_time_every_time_is_not_a_pattern(self):
        # 人每次都把「时间」改成真实时刻，这是填表习惯，不该被当成「起草口径错了」教给模型
        for i in range(3):
            rec = self._draft(时间="2026-12-01 09:00")
            matters.commit_draft(home=self.home, draft_id=rec["draft_id"],
                                 values={**rec["values"], "时间": f"2026-12-02 1{i}:00",
                                         "处理状态": "已处理"})
        hint = matters.fix_hint(home=self.home, matter="告警")
        self.assertNotIn("「时间」", hint)
        self.assertIn("处理状态", hint, "真正被反复修正的字段还要留着")

    def test_hint_picked_up_from_prompt_text(self):
        for _ in range(2):
            rec = self._draft()
            matters.commit_draft(home=self.home, draft_id=rec["draft_id"],
                                 values={**rec["values"], "处理状态": "已处理"})
        # kernel 用规则提示词去认事项：提示词里提到「告警」就该带上这段
        hint = matters.fix_hint_for_text("把这条告警写进「告警」表，做成草案", home=self.home)
        self.assertIn("处理状态", hint)


class ObjectHistoryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        matters.register(home=self.home, matter="告警",
                         fields=[{"name": "模块", "type": "text"},
                                 {"name": "处理状态", "type": "text"}])

    def tearDown(self):
        self._tmp.cleanup()

    def test_history_counts_same_object(self):
        # 同一对象的两次记录值不同（同值会被幂等键吞掉，那是防重复推送，不是这里的语义）
        for status in ("已处理", "已忽略"):
            matters.append(home=self.home, matter="告警",
                           values={"模块": "订单服务", "处理状态": status})
        rec = matters.save_draft(home=self.home, matter="告警",
                                 values={"模块": "订单服务", "处理状态": "未处理"})
        text = matters.object_history(home=self.home, rec=rec)
        self.assertIn("订单服务", text)
        self.assertIn("共 2 条", text)
        self.assertIn("已处理", text)

    def test_history_silent_when_object_is_new(self):
        matters.append(home=self.home, matter="告警",
                       values={"模块": "订单服务", "处理状态": "已处理"})
        rec = matters.save_draft(home=self.home, matter="告警",
                                 values={"模块": "缓存服务", "处理状态": "未处理"})
        self.assertEqual(matters.object_history(home=self.home, rec=rec), "",
                         "只来过一次不算老毛病，别硬凑一句")


if __name__ == "__main__":
    unittest.main()
