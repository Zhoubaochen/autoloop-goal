"""UI 文案铁律：标题旁边的说明文字不能再变成功能说明书。"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class UiCopyRuleTest(unittest.TestCase):
    def test_rule_is_written_down(self):
        agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        doc = (ROOT / "docs/ui-copy.md").read_text(encoding="utf-8")
        self.assertIn("UI 文案只写判断依据，不写功能说明", agents)
        self.assertIn("删掉这句话，用户会不会误解，或者做错操作", doc)
        self.assertIn("动态状态或数量", doc)
        self.assertIn("行动后果", doc)

    def test_page_subtitles_are_allowlisted(self):
        core = (ROOT / "autoloop/static/js/core.js").read_text(encoding="utf-8")
        block = re.search(r"const PAGE_INFO = \{(.*?)\n\};", core, re.S)
        self.assertIsNotNone(block, "PAGE_INFO 结构变了，先修测试再改页面")
        subtitles = [second for _first, second in
                     re.findall(r"['\"]([^'\"]*)['\"],\s*['\"]([^'\"]*)['\"]\]", block.group(1))]
        allowed = {"", "点选项直接回复，任务自动续跑"}
        for text in subtitles:
            self.assertIn(text, allowed, "新增页面副标题先按 docs/ui-copy.md 判定，再登记允许列表")


if __name__ == "__main__":
    unittest.main()
