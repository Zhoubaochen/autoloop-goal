"""钉钉 Stream 机器人命令与卡片字段的纯函数测试。"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from autoloop.channels import dingtalk_stream


class FakeKernel:
    def __init__(self):
        self.last_dispatch_reason = ""
        self.cards = {}
        self.jobs = {}

    def status(self):
        return {"rules": ["r1"], "jobs": 2, "open_cards": 1,
                "job_status": {"queued": 1, "running": 0, "waiting": 1,
                               "done": 0, "failed": 0}}

    def open_cards(self):
        return [{"id": "card_1", "title": "审批", "text": "请选",
                 "options": ["同意", "拒绝"]}]

    def trigger_manual(self, name, via=None):
        self.last_dispatch_reason = "规则«x»没开手动触发"
        return 0

    def trigger_chat(self, prompt, via=None, **kwargs):
        self.chat_prompt = prompt
        self.chat_kwargs = kwargs
        self.last_dispatch_reason = ""
        return SimpleNamespace(id="job_chat", agent="fake")

    def answer_card(self, card_id, choice, via=None):
        return object() if card_id == "card_1" else None

    def reload_rules(self):
        return None


class FakeConfig:
    def default_agent(self):
        return "fake"


class DingTalkStreamBotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self._old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        (self.home / "rules.json").write_text(json.dumps({"rules": []}), encoding="utf-8")
        self.kernel = FakeKernel()
        self.ch = dingtalk_stream.Channel({"cardFields": {}}, FakeConfig(), self.kernel)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old
        self.tmp.cleanup()

    def _msg(self, text):
        return SimpleNamespace(text=SimpleNamespace(content=text),
                               sender_staff_id="u1", sender_id="u1")

    def test_help_and_unknown(self):
        self.assertIn("/pending", self.ch._command(self._msg("/help")))
        self.assertIn("未知命令", self.ch._command(self._msg("/zzz")))

    def test_help_aliases(self):
        for text in ("/help", "/commands", "/h", "有哪些命令", "帮助", "菜单"):
            self.assertIn("可用命令", self.ch._command(self._msg(text)))

    def test_mention_without_space_is_stripped(self):
        self.assertIn("规则 1 条", self.ch._command(self._msg("@机器人/status")))
        self.assertIn("规则 1 条", self.ch._command(self._msg("@机器人 /status")))

    def test_status_pending(self):
        out = self.ch._command(self._msg("/status"))
        self.assertIn("规则 1 条", out)
        out = self.ch._command(self._msg("/pending"))
        self.assertIn("card_1", out)

    def test_run_reports_reason(self):
        out = self.ch._command(self._msg("/run 测试"))
        self.assertIn("没开手动触发", out)

    def test_new_creates_rule(self):
        out = self.ch._command(self._msg("/new 每日汇总 | 0 9 * * * | 汇总昨天数据"))
        self.assertIn("已创建规则", out)
        data = json.loads((self.home / "rules.json").read_text(encoding="utf-8"))
        self.assertEqual(data["rules"][0]["name"], "每日汇总")
        self.assertEqual(data["rules"][0]["when"], {"cron": "0 9 * * *"})

    def test_new_duplicate_does_not_overwrite(self):
        self.ch._command(self._msg("/new 重复 | manual | 做点事"))
        out = self.ch._command(self._msg("/new 重复 | manual | 做点事"))
        self.assertIn("已存在", out)

    def test_new_bad_cron(self):
        out = self.ch._command(self._msg("/new 坏的 | 0 9 * | 做点事"))
        self.assertIn("触发时间无效", out)

    def test_card_data_five_slots(self):
        data = dingtalk_stream._card_data(
            {"id": "c1", "title": "标题", "text": "正文", "options": ["1", "2", "3"]},
            {"cardFields": {}})
        self.assertEqual(data["btn1Text"], "1")
        self.assertEqual(data["btn3Visible"], "true")
        self.assertEqual(data["btn4Visible"], "false")
        self.assertEqual(data["btn5Visible"], "false")

    def test_notice_card_hides_buttons(self):
        data = dingtalk_stream._notice_card_data("完成", {"cardFields": {}}, "规则A")
        self.assertEqual(data["title"], "规则A")
        self.assertEqual(data["btn1Visible"], "false")

    def test_mutating_command_requires_allowed_user(self):
        ch = dingtalk_stream.Channel({"cardFields": {}, "allowedUserIds": ["u2"]},
                                     FakeConfig(), FakeKernel())
        self.assertIn("没有权限", ch._command(self._msg("/new 名字 | manual | 做事")))
        self.assertIn("没有权限", ch._command(self._msg("帮我查一下昨天失败的任务")))
        self.assertIn("规则 1 条", ch._command(self._msg("/status")))

    def test_plain_text_triggers_agent(self):
        out = self.ch._command(self._msg("帮我查一下昨天失败的任务"))
        self.assertIn("已收到", out)
        self.assertIn("job_chat", out)
        self.assertEqual(self.kernel.chat_prompt, "帮我查一下昨天失败的任务")

    def test_private_new_resets_session(self):
        old = SimpleNamespace(id="job_old", created="2026-01-01T00:00:00",
                              status="done", locked=False,
                              data={"chat_sender": "u1", "chat_session": "session-old"})
        self.kernel.jobs[old.id] = old
        reply = self.ch._command(self._msg("/new"))
        self.assertIn("新会话", reply)
        self.assertTrue(old.data.get("chat_closed"))
        self.assertEqual(old.data.get("chat_session"), "session-old")
        self.ch._command(self._msg("新会话第一句"))
        self.assertEqual(self.kernel.chat_kwargs.get("chat_session"), "")
        self.assertEqual(self.kernel.chat_kwargs.get("reuse_job_id"), "")

    def test_parse_when(self):
        self.assertEqual(dingtalk_stream._parse_when("manual"), {"manual": True})
        self.assertEqual(dingtalk_stream._parse_when("cron:0 9 * * *"),
                         {"cron": "0 9 * * *"})
        with self.assertRaises(ValueError):
            dingtalk_stream._parse_when("0 9 *")


if __name__ == "__main__":
    unittest.main()
