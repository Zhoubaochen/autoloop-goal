"""锁住「调 Agent 必须有可见忙碌态」这条交互铁律。"""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parent.parent


class AgentBusyRuleTest(unittest.TestCase):
    def test_global_agent_busy_exists(self):
        html = (ROOT / "autoloop/templates/index.html").read_text(encoding="utf-8")
        js = (ROOT / "autoloop/static/js/core.js").read_text(encoding="utf-8")
        css = (ROOT / "autoloop/static/css/base.css").read_text(encoding="utf-8")
        self.assertIn('id="agentBusy"', html)
        self.assertIn("AGENT_CALL_RULES", js)
        self.assertIn("agentBusyStart", js)
        self.assertIn("agentBusyEnd", js)
        self.assertIn(".agent-busy", css)
        for path in ("/turn", "/suggest-deliverables", "/assist", "/prompt-merge", "/confirm", "/try"):
            self.assertIn(path, js)

    def test_project_rule_is_written_down(self):
        agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("必须异步受理", agents)
        self.assertIn("AGENT_CALL_RULES", agents)
        self.assertIn("关页/刷新/断网都要能接上", agents)
        self.assertIn("只看系统级配置", agents)
        self.assertIn("目标 v3", agents)
        self.assertNotIn("goal_v2", agents)
        self.assertIn("beforeunload", (ROOT / "autoloop/static/js/core.js").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
