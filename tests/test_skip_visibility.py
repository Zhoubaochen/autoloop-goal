"""批次2：没产出东西也得让人看见。

三件事在这里钉死：
1. 被 when.match 挡掉的事件，会在归属会话里留一行「这次没处理 + 原因」；
2. 同一规则连续被挡只占一行（合并），不会刷出一片重复消息；
3. 跑完但一条草案都没写时，会话里明确写出来，而不是静悄悄当成功。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autoloop.factory.automation_chat import on_notice  # noqa: E402
from autoloop.factory.chats import ChatStore  # noqa: E402
from autoloop.factory import matters  # noqa: E402


class SkipVisibilityTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        self.store = ChatStore(self.home / "chat.sqlite3")
        self.cid = self.store.create(title="运维")["id"]
        # 规则文件：skip/done 都要靠它拿到 notify_chat / notify_on
        (self.home / "rules.json").write_text(json.dumps({"rules": [{
            "name": "P0告警入台账",
            "when": {"sources": ["http"], "types": ["ops.alert"]},
            "prompt": "处理 {object}",
            "agent": "fake",
            "notifyChat": self.cid,
            "notifyOn": "ask,done,fail,skip",
        }]}), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _bot_msgs(self):
        return [m for m in self.store.messages(self.cid) if m["role"] == "bot"]

    def _notice(self, **kw):
        base = {"kind": "skipped", "rule": "P0告警入台账", "job": "",
                "text": "「data.级别」是「P2」，规则只要 P0/P1"}
        base.update(kw)
        return base

    def test_skip_lands_in_chat_with_reason(self):
        got = on_notice(self._notice(), home=self.home)
        self.assertTrue(got["ok"], got)
        msgs = self._bot_msgs()
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("这次没处理", msgs[0]["content"])
        self.assertIn("P2", msgs[0]["content"])
        meta = json.loads(msgs[0]["meta"])["automation"]
        self.assertEqual(meta["kind"], "skip")
        self.assertEqual(meta["rule"], "P0告警入台账")

    def test_repeated_skip_merges_into_one_message(self):
        on_notice(self._notice(), home=self.home)
        on_notice(self._notice(n=2), home=self.home)
        on_notice(self._notice(n=3), home=self.home)
        msgs = self._bot_msgs()
        self.assertEqual(len(msgs), 1, "连续被挡不该刷屏，应该只占一行")
        self.assertIn("最近 3 条事件都没处理", msgs[0]["content"])

    def test_done_without_draft_says_so(self):
        got = on_notice({"kind": "result", "rule": "P0告警入台账",
                         "job": "job_none", "text": "看过了，不用处理"},
                        home=self.home)
        self.assertTrue(got["ok"], got)
        content = self._bot_msgs()[0]["content"]
        self.assertIn("看过了，不用处理", content)
        self.assertIn("没有写进任何草案", content)

    def test_done_claiming_missing_draft_is_called_out(self):
        # agent 嘴上说建了草案，目录里却没有：这种「说了没做」比不做更危险
        got = on_notice({"kind": "result", "rule": "P0告警入台账",
                         "job": "job_phantom",
                         "text": "已把这条告警做成待批准草案（草案 id：dff772473edae）"},
                        home=self.home)
        self.assertTrue(got["ok"], got)
        content = self._bot_msgs()[0]["content"]
        self.assertIn("dff772473edae", content)
        self.assertIn("查不到", content)

    def test_draft_carries_job_from_env(self):
        matters.register(home=self.home, matter="运维台账",
                         fields=[{"name": "标题", "type": "text"},
                                 {"name": "级别", "type": "text"}])
        old = os.environ.get("AUTOLOOP_JOB_ID")
        os.environ["AUTOLOOP_JOB_ID"] = "job_abc"
        try:
            rec = matters.save_draft(home=self.home, matter="运维台账",
                                     values={"标题": "磁盘告警", "级别": "P0"},
                                     chat=self.cid)
        finally:
            if old is None:
                os.environ.pop("AUTOLOOP_JOB_ID", None)
            else:
                os.environ["AUTOLOOP_JOB_ID"] = old
        self.assertEqual(rec["job"], "job_abc")
        self.assertEqual(len(matters.list_drafts(home=self.home, job="job_abc")), 1)
        self.assertEqual(matters.list_drafts(home=self.home, job="job_other"), [])


if __name__ == "__main__":
    unittest.main()
