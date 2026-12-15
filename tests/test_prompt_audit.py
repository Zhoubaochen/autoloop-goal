"""提示词审计与资源信号：删减结构之后，别让结构悄悄长回来。"""

import unittest

from autoloop.automation import build_automation_prompt
from autoloop.prompt_audit import audit_stack, audit_text
from autoloop.prompts import DEFAULT_PROMPT_TEMPLATES, DEFAULT_SYSTEM_PROMPT
from autoloop.protocol import with_contract


class TestAuditRules(unittest.TestCase):
    def test_duplicate_sentence_flagged(self):
        text = "改完跑测试再下结论。改完跑测试再下结论。"
        kinds = [f.kind for f in audit_text(text, "x")]
        self.assertIn("重复句", kinds)

    def test_short_repeat_not_flagged(self):
        """“没有事项写 {}。”这类必要重复不该被当成冗余。"""
        kinds = [f.kind for f in audit_text("没有事项写 {}。没有事项写 {}。", "x")]
        self.assertNotIn("重复句", kinds)

    def test_booster_words_flagged(self):
        text = "必须仔细检查。务必核对。严格按格式。"
        kinds = [f.kind for f in audit_text(text, "x")]
        self.assertIn("强化词", kinds)

    def test_fixed_steps_flagged(self):
        text = "第一步读文件，第二步改代码，第三步跑测试。"
        kinds = [f.kind for f in audit_text(text, "x")]
        self.assertIn("固定步骤", kinds)

    def test_long_paragraph_flagged(self):
        text = "先说明。" + "这是一段很长的工具说明书，重复解释调用顺序与参数含义。" * 20
        kinds = [f.kind for f in audit_text(text, "x")]
        self.assertIn("超长段落", kinds)

    def test_code_fence_not_audited(self):
        """示例 JSON 里的文字不参与审计，否则每条约定都会被误报。"""
        text = "按下面格式返回：\n\n```agent-autoloop\n{\"ask\": []}\n```\n"
        self.assertEqual(audit_text(text, "x"), [])


class TestAuditStack(unittest.TestCase):
    def test_current_templates_have_no_p0(self):
        findings = audit_stack(DEFAULT_SYSTEM_PROMPT,
                               DEFAULT_PROMPT_TEMPLATES["contract"],
                               DEFAULT_PROMPT_TEMPLATES["automationDiscipline"],
                               sample_rule="检查 reports 目录里今天新增的报告并汇总成草稿。")
        self.assertEqual([f for f in findings if f.level == "P0"], [],
                         "默认模板不该有 P0；有就说明结构又长回去了")

    def test_current_templates_have_no_duplicate_or_booster(self):
        findings = audit_stack(DEFAULT_SYSTEM_PROMPT,
                               DEFAULT_PROMPT_TEMPLATES["contract"],
                               DEFAULT_PROMPT_TEMPLATES["automationDiscipline"])
        kinds = {f.kind for f in findings}
        self.assertNotIn("重复句", kinds)
        self.assertNotIn("强化词", kinds)

    def test_short_sample_is_not_p0(self):
        """32 字的规则摊不薄包裹，别拿它判 P0。"""
        findings = audit_stack(DEFAULT_SYSTEM_PROMPT,
                               DEFAULT_PROMPT_TEMPLATES["contract"],
                               DEFAULT_PROMPT_TEMPLATES["automationDiscipline"],
                               sample_rule="看看日志。")
        ratio = [f for f in findings if f.kind == "包裹占比"]
        self.assertTrue(ratio)
        self.assertNotEqual(ratio[0].level, "P0")

    def test_long_sample_reports_overhead(self):
        findings = audit_stack(DEFAULT_SYSTEM_PROMPT,
                               DEFAULT_PROMPT_TEMPLATES["contract"],
                               DEFAULT_PROMPT_TEMPLATES["automationDiscipline"],
                               sample_rule="整理报告。" * 30)
        self.assertTrue(any(f.kind == "包裹占比" for f in findings))


class TestBudgetSignal(unittest.TestCase):
    def test_budget_line_only_when_known(self):
        no = build_automation_prompt("查日志", "", False)
        self.assertNotIn("[时间预算]", no)
        yes = build_automation_prompt("查日志", "", False, budget_seconds=180)
        self.assertIn("[时间预算] 本轮硬超时 180 秒", yes)

    def test_budget_is_verbatim_from_config(self):
        """配置写多少就报多少：180 和 3600 都要原样出现，不做四舍五入。"""
        for sec in (180, 3600):
            text = build_automation_prompt("查日志", "", False, budget_seconds=sec)
            self.assertIn(f"本轮硬超时 {sec} 秒", text)

    def test_budget_warns_against_handoff_note(self):
        """num 秒内做不完就说明做到哪，而不是留一张没人接的交接条。"""
        text = build_automation_prompt("查日志", "", False, budget_seconds=180)
        self.assertIn("不要写交接备注", text)


class TestTrimmedShape(unittest.TestCase):
    def test_wrapper_is_lighter(self):
        """同一句话的包裹量不超过 700 字，超了就是又加结构了。"""
        text = with_contract(
            build_automation_prompt("检查 reports 并汇总。", "", False,
                                    discipline=DEFAULT_PROMPT_TEMPLATES["automationDiscipline"]),
            system_prompt=DEFAULT_SYSTEM_PROMPT,
            contract=DEFAULT_PROMPT_TEMPLATES["contract"])
        self.assertLess(len(text), 700, f"包裹过长：{len(text)} 字")

    def test_contract_keeps_protocol_shape(self):
        text = DEFAULT_PROMPT_TEMPLATES["contract"]
        for token in ("agent-autoloop", "evidence", "ask", "artifact"):
            self.assertIn(token, text)
        self.assertIn("长度按信息量决定", text)


if __name__ == "__main__":
    unittest.main()
