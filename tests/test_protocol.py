"""iCode 这类通用 Agent 不会严格照格式回复，这里把常见走样的写法都钉死。

每一条都对应真实会遇到的情况：写 ```json 而不是 agent-autoloop、JSON 里用中文标点、
结尾多一个逗号、干脆不加围栏、ask 只写一句话……以前这些要么解析不出来（整轮结果丢了），
要么格式不合格就直接把卡片丢掉（用户以为没反应）。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop.protocol import (  # noqa: E402
    AGENT_CONTRACT, REPAIR_PROMPT, build_receipt, parse_protocol_block,
    split_protocol_block, with_contract,
)
from autoloop.prompts import with_system_prompt  # noqa: E402


class TestAgentOutputTolerance(unittest.TestCase):
    def test_standard_block(self):
        out = '早上好，今天有三件事。\n\n```agent-autoloop\n{"ask": []}\n```'
        reply, block = split_protocol_block(out)
        self.assertEqual(reply, "早上好，今天有三件事。")
        self.assertEqual(block, {"ask": []})

    def test_json_fence_is_accepted(self):
        """很多模型习惯写 ```json，不能因此丢掉整轮回执。"""
        out = '做完了。\n```json\n{"notice": ["已完成"]}\n```'
        reply, block = split_protocol_block(out)
        self.assertEqual(reply, "做完了。")
        self.assertEqual(block, {"notice": ["已完成"]})

    def test_bare_json_without_fence(self):
        out = '检查完了，没发现问题。\n{"later": [3600]}'
        reply, block = split_protocol_block(out)
        self.assertEqual(reply, "检查完了，没发现问题。")
        self.assertEqual(block, {"later": [3600]})

    def test_chinese_punctuation_and_trailing_comma(self):
        out = '```agent-autoloop\n{"ask": [{"title": "要不要继续"，"options": ["继续", "暂停"]}，],}\n```'
        block = parse_protocol_block(out)
        self.assertIsNotNone(block, "中文标点/尾逗号的 JSON 没被修好")
        self.assertEqual(block["ask"][0]["title"], "要不要继续")

    def test_plain_body_json_is_not_eaten(self):
        """正文里的普通 JSON（没有回执字段）不能被当成协议块删掉。"""
        out = '接口返回 {"code": 200, "data": {"id": 1}}，一切正常。'
        reply, block = split_protocol_block(out)
        self.assertIsNone(block)
        self.assertIn('"code": 200', reply)

    def test_no_block_keeps_reply(self):
        out = "早上好，今天有 3 个待办。"
        r = build_receipt("job_t", out)
        self.assertEqual(r.reply, "早上好，今天有 3 个待办。")
        self.assertEqual(r.source, "none")
        self.assertEqual(r.ask, [])

    def test_block_answer_shape(self):
        """ask 写成字符串、notice 写成字符串，都要能接住。"""
        out = ('```agent-autoloop\n{"ask": "要不要继续推进？", "notice": "已经处理了 3 个",'
               ' "later": 3600}\n```')
        r = build_receipt("job_s", out)
        self.assertEqual(len(r.ask), 1)
        self.assertEqual(r.ask[0], "要不要继续推进？")
        self.assertEqual(r.notice, ["已经处理了 3 个"])
        self.assertEqual(r.later, [3600])

    def test_last_block_wins(self):
        """模型把示例和真正的回执都写出来时，取最后一个。"""
        out = ('示例：```agent-autoloop\n{"ask": [{"title": "示例"}]}\n```\n'
               '实际：```agent-autoloop\n{"ask": [{"title": "真实"}]}\n```')
        block = parse_protocol_block(out)
        self.assertEqual(block["ask"][0]["title"], "真实")


class TestContractPlacement(unittest.TestCase):
    def test_format_rules_sandwich_task(self):
        """格式要求放在最前、任务之后再说一次：长任务里模型最容易忘记收尾。"""
        text = with_contract("把今天的待办整理成三条。")
        self.assertTrue(text.startswith(AGENT_CONTRACT[:20]), "格式要求没有放在最前面")
        self.assertLess(text.index("把今天的待办"), text.index("最后提醒"),
                        "任务应该夹在格式说明和最后提醒之间")
        self.assertIn("agent-autoloop", text)
        self.assertIn("长度按信息量决定", text)
        self.assertNotIn("最多 8 行", text, "提示词不应再限制正文最多 8 行")
        self.assertLess(len(text), 1600, "契约太长，通用 Agent 会把它当另一份需求")

    def test_no_double_injection(self):
        """用户自己已经给了围栏约定，就不再追加一份。"""
        text = with_contract("输出格式：```agent-autoloop，最后附一个块。")
        self.assertNotIn("[输出约定]", text)

    def test_bare_word_does_not_suppress_contract(self):
        """正文只是提到 agent-autoloop 这个词（证据说明），不能把约定顶掉。"""
        text = with_contract("在 agent-autoloop JSON 里附 evidence。")
        self.assertIn("[输出约定]", text)

    def test_repair_prompt_has_no_placeholder(self):
        self.assertNotIn("<KEEP>", REPAIR_PROMPT)
        self.assertIn("空对象 {}", REPAIR_PROMPT)

    def test_empty_prompt(self):
        got = with_contract("")
        self.assertTrue(got.startswith(AGENT_CONTRACT), got)
        self.assertIn("[最后提醒]", got)

    def test_custom_contract_is_used(self):
        custom = """[自定义输出约定]
正文之后必须附 ```agent-autoloop JSON。"""
        text = with_contract("检查构建日志", contract=custom,
                             system_prompt="[自定义系统提示词]")
        self.assertTrue(text.startswith("[自定义系统提示词]"))
        self.assertIn("[自定义输出约定]", text)
        self.assertNotIn("[输出约定]", text)

    def test_system_prompt_sits_before_contract(self):
        text = with_contract("检查构建日志", system_prompt="[自定义系统提示词]\n先看事实。")
        self.assertTrue(text.startswith("[自定义系统提示词]"))
        self.assertLess(text.index("[自定义系统提示词]"), text.index("[输出约定"))
        self.assertIn("检查构建日志", text)

    def test_empty_system_prompt_keeps_original(self):
        self.assertEqual(with_system_prompt("原任务", ""), "原任务")
        self.assertEqual(with_system_prompt("原任务", "   "), "原任务")

    def test_system_prompt_not_duplicated(self):
        head = "[自定义系统提示词]\n先看事实。"
        text = with_system_prompt(head + "\n\n原任务", head)
        self.assertEqual(text.count("[自定义系统提示词]"), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
