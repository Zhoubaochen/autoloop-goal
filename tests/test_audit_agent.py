"""审计里的「调 Agent」那一类：请求与响应真的被记下来，且能被查出来。

为什么要单独一张测试：这一类是审计里唯一记正文的（其余一律只记人话动作），
一旦截断逻辑、字段名或筛选写错，事后就再也追不回「它当时看到什么、答了什么」。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

from autoloop import agent as A
from autoloop import audit


def _log() -> audit.AuditLog:
    tmp = Path(tempfile.mkdtemp())
    return audit.AuditLog(tmp / "audit.sqlite3")


class AgentAuditTest(unittest.TestCase):
    def setUp(self):
        self.lg = _log()
        audit.bind(self.lg)
        audit.clear_tags()

    def tearDown(self):
        audit.bind(None)
        audit.clear_tags()

    def test_agent_call_keeps_prompt_and_reply(self):
        self.lg.agent_call(agent="claude", job="j-1", ok=True, ms=1234,
                           prompt="把这张工单的风险点列出来", reply="结论：有两个风险点。",
                           session="sess-9", cwd="/work/repo")
        rows = self.lg.query(kind="agent")
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["kind"], "agent")
        self.assertEqual(r["action"], "调 Agent")
        self.assertEqual(r["method"], "AGENT")
        self.assertEqual(r["status"], 200)
        self.assertEqual(r["ms"], 1234)
        self.assertIn("claude", r["target"])
        d = json.loads(r["extra"])
        self.assertEqual(d["agent"], "claude")
        self.assertEqual(d["job"], "j-1")
        self.assertTrue(d["ok"])
        self.assertEqual(d["prompt"], "把这张工单的风险点列出来")
        self.assertEqual(d["reply"], "结论：有两个风险点。")
        self.assertEqual(d["session"], "sess-9")
        self.assertFalse(d["promptTruncated"])

    def test_long_text_is_clipped_but_length_kept(self):
        long_prompt = "问" * (audit.CLIP + 500)
        self.lg.agent_call(agent="a", job="j", prompt=long_prompt, reply="好")
        d = json.loads(self.lg.query(kind="agent")[0]["extra"])
        self.assertEqual(len(d["prompt"]), audit.CLIP)
        self.assertEqual(d["promptChars"], audit.CLIP + 500)
        self.assertTrue(d["promptTruncated"])

    def test_failure_is_500_and_keeps_error(self):
        self.lg.agent_call(agent="a", job="j", ok=False, prompt="p",
                           error="Agent 退出码 3；stderr: boom")
        r = self.lg.query(kind="agent")[0]
        self.assertEqual(r["status"], 500)
        self.assertIn("退出码 3", json.loads(r["extra"])["error"])

    def test_context_tags_land_in_extra(self):
        """会话号、操作人、IP 是线程上下文里的，得并进同一条记录，否则对不回是哪次对话。"""
        audit.tag(cid="c-42", actor="小王", ip="10.0.0.7", via="chat", turn="t-1")
        self.lg.agent_call(agent="claude", job="j-2", prompt="hi", reply="yo")
        r = self.lg.query(kind="agent")[0]
        self.assertEqual(r["actor"], "小王")
        self.assertEqual(r["ip"], "10.0.0.7")
        self.assertIn("c-42", r["target"])
        d = json.loads(r["extra"])
        self.assertEqual((d["cid"], d["via"], d["turn"]), ("c-42", "chat", "t-1"))

    def test_query_can_find_by_prompt_text(self):
        self.lg.agent_call(agent="a", job="j", prompt="帮我查一下部署失败的原因", reply="ok")
        self.lg.agent_call(agent="a", job="j", prompt="另一件事", reply="ok")
        hit = self.lg.query(q="部署失败", kind="agent")
        self.assertEqual(len(hit), 1)

    def test_today_counts_agent_calls(self):
        self.lg.agent_call(agent="a", job="j", prompt="p", reply="r")
        self.assertGreaterEqual(self.lg.today()["agents"], 1)

    def test_old_database_gets_extra_column(self):
        """老库没有 extra 列：升级后要能自动补上，而不是第一声插入就报错。"""
        tmp = Path(tempfile.mkdtemp()) / "old.sqlite3"
        conn = sqlite3.connect(str(tmp))
        conn.executescript(
            "CREATE TABLE audit (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, ip TEXT,"
            " actor TEXT, role TEXT, method TEXT, path TEXT, action TEXT, target TEXT,"
            " status INTEGER, ms INTEGER, ua TEXT, kind TEXT);")
        conn.execute("INSERT INTO audit (ts,action,kind) VALUES ('2026-12-01T10:00:00','旧记录','change')")
        conn.commit()
        conn.close()
        lg = audit.AuditLog(tmp)
        lg.agent_call(agent="a", job="j", prompt="p", reply="r")
        rows = lg.query(limit=10)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["kind"], "agent")
        self.assertTrue(rows[0]["extra"])


class RunAgentAuditTest(unittest.TestCase):
    """真的起一个进程跑一轮，确认 run_agent 这一层把请求/响应记下来了。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.tmp)
        self.lg = audit.AuditLog(self.tmp / "audit.sqlite3")
        audit.bind(self.lg)
        audit.clear_tags()

    def tearDown(self):
        audit.bind(None)
        audit.clear_tags()
        if self.old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self.old

    def test_run_agent_records_request_and_response(self):
        cfg = {"name": "测试Agent", "use": "command", "timeout": 30,
               "command": [sys.executable, "-c",
                           "print('结论：看过仓库了，没发现问题')"]}
        audit.tag(cid="c-9", actor="小李", ip="127.0.0.1", via="chat")
        r = A.run_agent(cfg, "看一眼仓库有没有脏文件", allow_repair=False)
        self.assertTrue(r.ok)
        rows = self.lg.query(kind="agent")
        self.assertEqual(len(rows), 1)
        d = json.loads(rows[0]["extra"])
        self.assertEqual(d["agent"], "测试Agent")
        self.assertEqual(d["cid"], "c-9")
        self.assertEqual(d["via"], "chat")
        self.assertIn("看一眼仓库有没有脏文件", d["prompt"])
        self.assertIn("没发现问题", d["reply"])
        self.assertTrue(d["ok"])

    def test_records_real_agent_name_from_adapter(self):
        """opencode / icode 的配置里没有 name，只有 adapter/use：审计要写 opencode，不能全写 "agent"。"""
        cfg = {"adapter": "opencode", "use": "opencode", "timeout": 30,
               "command": [sys.executable, "-c", "print('ok')"]}
        r = A.run_agent(cfg, "看一下", allow_repair=False)
        self.assertTrue(r.ok)
        d = json.loads(self.lg.query(kind="agent")[0]["extra"])
        self.assertEqual(d["agent"], "opencode")
        self.assertIn("opencode", self.lg.query(kind="agent")[0]["target"])

    def test_run_agent_records_failure(self):
        cfg = {"name": "坏Agent", "use": "command", "timeout": 30,
               "command": [sys.executable, "-c",
                           "import sys; print('boom', file=sys.stderr); sys.exit(3)"]}
        r = A.run_agent(cfg, "跑一下", allow_repair=False)
        self.assertFalse(r.ok)
        d = json.loads(self.lg.query(kind="agent")[0]["extra"])
        self.assertFalse(d["ok"])
        self.assertTrue(d["error"])


if __name__ == "__main__":
    unittest.main()
