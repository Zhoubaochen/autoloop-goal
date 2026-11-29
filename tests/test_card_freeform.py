"""拍板卡片「自定义回复」的单测。

用户诉求：卡片给了几个选项，也得能自己写一句话当回答（选项是常见答案，不是只能选它）。
后端本来就把「不是选项原文」的输入当自由文本处理，这里把这条链路钉住，
顺便盯住回复页（/reply 与 /v1/answer）也要留自由输入框。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop.config import Config  # noqa: E402
from autoloop.kernel import Card, Job, Kernel, resolve_choice  # noqa: E402
from autoloop.sources.http import render_reply_page  # noqa: E402
from autoloop.store import Store  # noqa: E402


class ResolveChoiceTest(unittest.TestCase):
    def test_text_not_in_options_kept_verbatim(self):
        card = Card(id="c", job_id="j", title="t", text="", key="answer", options=["继续", "暂停"])
        answer, idx = resolve_choice(card, "先备份再继续，别动生产库")
        self.assertEqual(answer, "先备份再继续，别动生产库")
        self.assertEqual(idx, -1)          # -1 = 不是选出来的，是用户自己写的

    def test_index_still_works(self):
        card = Card(id="c", job_id="j", title="t", text="", key="answer", options=["继续", "暂停"])
        self.assertEqual(resolve_choice(card, 1), ("暂停", 1))
        self.assertEqual(resolve_choice(card, "0"), ("继续", 0))

    def test_option_text_still_works(self):
        card = Card(id="c", job_id="j", title="t", text="", key="answer", options=["继续", "暂停"])
        self.assertEqual(resolve_choice(card, "继续"), ("继续", 0))


class FreeformAnswerTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="alcard-"))
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        self.store = Store(self.home / "autoloop.db")
        self.kernel = Kernel(Config(agents={"a": {"use": "command",
                                                  "command": ["true"]}}),
                             self.store)
        job = Job(id="job_1", rule="demo", agent="a", cwd="", prompt="原始任务",
                  event_id="ev_1", etype="cron.demo", object="demo", hop=0,
                  status="waiting")
        self.kernel.jobs[job.id] = job
        self.card = Card(id="card_1", job_id=job.id, title="要继续吗",
                         text="脚本已经清点完 12 个文件", key="answer",
                         options=["继续", "暂停"])
        self.kernel.cards[self.card.id] = self.card

    def tearDown(self):
        self.store.close()
        os.environ.pop("AGENT_AUTOLOOP_HOME", None)

    def test_trigger_chat_creates_once_job(self):
        job = self.kernel.trigger_chat("帮我查一下昨天失败的任务",
                                       via={"by": "钉钉:u1", "ip": ""})
        self.assertIsNotNone(job)
        self.assertEqual(job.rule, "钉钉对话")
        self.assertEqual(job.status, "queued")
        self.assertIn("帮我查一下昨天失败的任务", job.prompt)
        self.assertEqual(job.via_by, "钉钉:u1")
        self.assertIn("agent-autoloop", job.prompt)

    def test_private_chat_reuses_same_job_and_session(self):
        job = self.kernel.trigger_chat("第一句", via={"by": "钉钉:u1", "ip": ""},
                                       chat_sender="u1", chat_session="s1")
        job.status = "done"
        again = self.kernel.trigger_chat("第二句", via={"by": "钉钉:u1", "ip": ""},
                                         chat_sender="u1", chat_session="s1",
                                         reuse_job_id=job.id)
        self.assertEqual(again.id, job.id)
        self.assertEqual(again.status, "queued")
        self.assertIn("第二句", again.prompt)
        self.assertEqual(again.data.get("chat_session"), "s1")

    def test_custom_text_starts_next_round(self):
        new_job = self.kernel.answer_card(self.card.id, "先只处理 .log 文件，其余跳过")
        self.assertIsNotNone(new_job)
        self.assertEqual(self.card.status, "answered")
        self.assertEqual(self.card.answer, "先只处理 .log 文件，其余跳过")
        # 续跑提示词里要明确告诉 Agent「这是自由输入，不是选项」，否则它会当成选项理解
        self.assertIn("（用户自由输入，不是选项）：先只处理 .log 文件，其余跳过",
                      new_job.prompt)
        self.assertIn("[你上一轮问我的问题]", new_job.prompt)
        self.assertNotIn("← 用户选的就是这个", new_job.prompt)

    def test_option_choice_still_marks_index(self):
        new_job = self.kernel.answer_card(self.card.id, 0)
        self.assertIn("选项 1（共 2 个）：继续", new_job.prompt)
        self.assertIn("← 用户选的就是这个", new_job.prompt)

    def test_custom_text_that_reads_negative_closes(self):
        # 自由输入里写「不用了」仍然按否定处理，别起一轮空跑
        self.assertIsNone(self.kernel.answer_card(self.card.id, "算了，不用了"))
        self.assertTrue(self.kernel.last_answer_closed)


class ReplyPageTest(unittest.TestCase):
    def test_reply_page_keeps_free_input_when_options_exist(self):
        card = Card(id="card_1", job_id="job_1", title="要继续吗", text="",
                    key="answer", options=["继续", "暂停"])
        view = {"id": card.id, "title": card.title, "text": card.text,
                "options": list(card.options)}
        page = render_reply_page(
            type("K", (), {"open_cards": lambda self: [view]})())
        self.assertIn('name="choice"', page)                    # 自由输入框在
        self.assertIn("或输入其它描述作为回复…", page)            # 有选项时提示写别的
        self.assertIn("/v1/answer?card=card_1&choice=0", page)  # 选项按钮也在


if __name__ == "__main__":
    unittest.main()
