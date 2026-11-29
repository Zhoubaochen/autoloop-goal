"""规则「复制」与「对话式写提示词」的单测：不依赖 flask，也不起服务。

覆盖：
1. 复制出来的副本名字自动去重、一律停用，原规则不动；
2. 写提示词那一步只跑一次 Agent、拿回纯文本（引号/代码块/前缀会被剥掉），
   失败时抛的是能直接显示给用户的 CommandAgentError。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autoloop.agent import (CommandAgentError, _unwrap_draft,  # noqa: E402
                            build_draft_prompt, draft_prompt)
from autoloop.webapp import copy_rule_dict  # noqa: E402

RULES = [
    {"name": "daily-log-check", "when": {"cron": "0 9 * * *"}, "prompt": "查日志"},
    {"name": "daily-log-check-副本", "when": {"cron": "0 9 * * *"}, "prompt": "查日志"},
]


class CopyRuleTest(unittest.TestCase):
    def test_copy_is_disabled_and_renamed(self):
        new = copy_rule_dict(RULES, "daily-log-check")
        self.assertEqual(new["name"], "daily-log-check-副本2")   # 已有 -副本 就往后排
        self.assertFalse(new["enabled"])
        self.assertEqual(new["prompt"], "查日志")               # 其它字段照抄
        self.assertEqual(len(RULES), 2)                        # 原列表不动

    def test_copy_keeps_cron_and_when(self):
        new = copy_rule_dict(RULES, "daily-log-check")
        self.assertEqual(new["when"], {"cron": "0 9 * * *"})
        self.assertIsNot(new["when"], RULES[0]["when"])   # 嵌套 dict 也要独立

    def test_copy_with_user_picked_name(self):
        new = copy_rule_dict(RULES, "daily-log-check", "  daily-log-check-copy  ")
        self.assertEqual(new["name"], "daily-log-check-copy")
        self.assertFalse(new["enabled"])

    def test_copy_rejects_duplicate_name(self):
        with self.assertRaises(ValueError):
            copy_rule_dict(RULES, "daily-log-check", "daily-log-check-副本")

    def test_copy_rejects_same_name(self):
        with self.assertRaises(ValueError):
            copy_rule_dict(RULES, "daily-log-check", "daily-log-check")

    def test_copy_missing_rule(self):
        with self.assertRaises(KeyError):
            copy_rule_dict(RULES, "不存在的规则")


class DraftPromptTest(unittest.TestCase):
    def test_build_prompt_contains_ask_and_context(self):
        p = build_draft_prompt("每天检查日志", {"name": "log", "cron": "0 9 * * *"})
        self.assertIn("每天检查日志", p)
        self.assertIn("log", p)
        self.assertIn("0 9 * * *", p)
        self.assertIn("只输出提示词正文", p)

    def test_unwrap_strips_fence_quotes_prefix(self):
        self.assertEqual(_unwrap_draft("```\n查日志\n```"), "查日志")
        self.assertEqual(_unwrap_draft('"查日志"'), "查日志")
        self.assertEqual(_unwrap_draft("提示词：查日志"), "查日志")
        self.assertEqual(_unwrap_draft("「查日志」"), "查日志")

    def _cfg(self, code: str):
        # 用当前解释器当假 agent：真起一个子进程，走的是和 iCode 一样的
        # resolve_argv / _popen_run 路径
        return {"command": [sys.executable, "-c", code]}

    def test_draft_runs_agent_once(self):
        got = draft_prompt(self._cfg("print('检查日志里的 ERROR，有就汇总发卡片')"),
                           "每天检查日志")
        self.assertEqual(got, "检查日志里的 ERROR，有就汇总发卡片")

    def test_draft_survives_chatty_output(self):
        got = draft_prompt(self._cfg("print('提示词：查日志')"), "查日志")
        self.assertEqual(got, "查日志")

    def test_draft_without_agent_config(self):
        with self.assertRaises(CommandAgentError):
            draft_prompt({}, "查日志")

    def test_draft_empty_ask(self):
        with self.assertRaises(CommandAgentError):
            draft_prompt(self._cfg("print('x')"), "   ")


if __name__ == "__main__":
    unittest.main()
