"""Agent 原生会话（iCode `-s` / OpenCode `--session`）与 autoloop 会话的对接。

三条要锁住的事：
1. 命令里真的带上了 `--session`，而且插在子命令后面（插错位置 CLI 会当成提示词）；
2. OpenCode 的 JSONL 输出能拆出「正文」和「会话 id」，不会被当成回答正文存下来；
3. 会话 id 进了 chat.sqlite3，下一句能续上；换项目、截断消息时会被丢掉。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from autoloop import agent as A
from autoloop.factory.chats import ChatStore

# 假 OpenCode：按真机的 JSONL 形状吐三行（step_start / text / step_finish）
FAKE_OPENCODE = r"""
import json, sys
sid = ""
args = sys.argv[1:]
for i, a in enumerate(args):
    if a == "--session":
        sid = args[i + 1]
if not sid:
    sid = "ses_new_from_agent"
print(json.dumps({"type": "step_start", "sessionID": sid}))
print(json.dumps({"type": "text", "sessionID": sid,
                  "part": {"type": "text", "text": "收到"}}))
print(json.dumps({"type": "step_finish", "sessionID": sid}))
"""


class ResolveArgvTest(unittest.TestCase):
    def test_opencode_session_flags_go_after_run(self):
        cfg = {"adapter": "opencode",
               "command": ["opencode", "run", "--dir", "{cwd}", "{prompt}"]}
        argv = A.resolve_argv(cfg, "你好", cwd="/tmp/x",
                              session_id="ses_123", json_output=True)
        self.assertEqual(argv[0], "opencode")
        self.assertEqual(argv[1], "run")
        self.assertIn("--session", argv)
        self.assertEqual(argv[argv.index("--session") + 1], "ses_123")
        self.assertIn("--format", argv)
        self.assertEqual(argv[argv.index("--format") + 1], "json")
        # 提示词还在最后，没被参数挤到前面去
        self.assertEqual(argv[-1], "你好")

    def test_no_session_means_no_flags(self):
        cfg = {"adapter": "opencode",
               "command": ["opencode", "run", "{prompt}"]}
        argv = A.resolve_argv(cfg, "你好", cwd="/tmp/x")
        self.assertNotIn("--session", argv)
        self.assertNotIn("--format", argv)

    def test_unknown_adapter_is_left_alone(self):
        # 自己写的命令行 Agent 不认识 --session，硬塞会把它当参数收下然后报错
        cfg = {"use": "command", "command": [sys.executable, "-c", "print(1)"]}
        argv = A.resolve_argv(cfg, "你好", session_id="ses_1", json_output=True)
        self.assertNotIn("--session", argv)


class SplitOutputTest(unittest.TestCase):
    def test_opencode_jsonl(self):
        out = "\n".join([
            json.dumps({"type": "step_start", "sessionID": "ses_abc"}),
            json.dumps({"type": "text", "sessionID": "ses_abc",
                        "part": {"type": "text", "text": "第一段"}}),
            json.dumps({"type": "text", "sessionID": "ses_abc",
                        "part": {"type": "text", "text": "第二段"}}),
            json.dumps({"type": "step_finish", "sessionID": "ses_abc"}),
        ])
        text, sid = A._split_session_output(out, "opencode")
        self.assertEqual(sid, "ses_abc")
        self.assertEqual(text, "第一段\n第二段")

    def test_opencode_only_events_gives_empty_text(self):
        # 整轮全是工具调用、没有 text 事件：不能把 JSONL 当回答塞给人看
        out = json.dumps({"type": "step_finish", "sessionID": "ses_x"})
        text, sid = A._split_session_output(out, "opencode")
        self.assertEqual(sid, "ses_x")
        self.assertEqual(text, "")

    def test_icode_shape(self):
        out = json.dumps({"session_id": "s-1", "result": "好的"})
        text, sid = A._split_session_output(out, "icode")
        self.assertEqual((text, sid), ("好的", "s-1"))

    def test_plain_text_passes_through(self):
        text, sid = A._split_session_output("就是一句话，不是 JSON", "")
        self.assertEqual((text, sid), ("就是一句话，不是 JSON", ""))


class RunAgentSessionTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp()) / "home"
        self.home.mkdir()
        self.old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        self.script = self.home / "fake_opencode.py"
        self.script.write_text(FAKE_OPENCODE, encoding="utf-8")

    def tearDown(self):
        if self.old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self.old

    def cfg(self) -> dict:
        return {"adapter": "opencode",
                "command": [sys.executable, str(self.script), "run", "{prompt}"],
                "timeout": 30}

    def test_first_turn_creates_and_returns_session(self):
        r = A.run_agent(self.cfg(), "你好", cwd=str(self.home),
                        capture_session=True, timeout=30, allow_repair=False)
        self.assertTrue(r.ok, r.error)
        self.assertEqual(r.output.strip(), "收到")
        self.assertEqual(r.session_id, "ses_new_from_agent")

    def test_resume_passes_existing_session(self):
        r = A.run_agent(self.cfg(), "又一句", cwd=str(self.home),
                        capture_session=True, session_id="ses_old",
                        timeout=30, allow_repair=False)
        self.assertTrue(r.ok, r.error)
        # 假 Agent 把传进来的 session 原样回显，说明 --session 真的到了命令行
        self.assertEqual(r.session_id, "ses_old")


class ChatStoreSessionTest(unittest.TestCase):
    def setUp(self):
        self.store = ChatStore(Path(tempfile.mkdtemp()) / "chat.sqlite3")
        self.cid = self.store.create("测试会话")["id"]

    def test_set_and_read(self):
        self.assertEqual(self.store.session(self.cid), {"id": "", "agent": ""})
        self.store.set_session(self.cid, "ses_1", "gpt-5")
        self.assertEqual(self.store.session(self.cid), {"id": "ses_1", "agent": "gpt-5"})

    def test_change_project_drops_session(self):
        # Agent 的会话是按目录存的：换了项目还续旧会话，等于在别的项目上下文里干活
        self.store.set_session(self.cid, "ses_1", "gpt-5")
        self.store.set_project(self.cid, "p-2")
        self.assertEqual(self.store.session(self.cid)["id"], "")

    def test_truncate_drops_session(self):
        # 消息被截断了，Agent 那边还记着被删掉的那几轮
        self.store.append(self.cid, "user", "第一句")
        self.store.set_session(self.cid, "ses_1", "gpt-5")
        self.store.truncate_after(self.cid, 1, include=True)
        self.assertEqual(self.store.session(self.cid)["id"], "")

    def test_old_db_gets_columns(self):
        import sqlite3
        path = Path(tempfile.mkdtemp()) / "old.sqlite3"
        conn = sqlite3.connect(str(path))
        conn.executescript(
            "CREATE TABLE chats (id TEXT PRIMARY KEY, title TEXT, agent TEXT,"
            " project TEXT, actor TEXT, created TEXT, updated TEXT);"
            "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " chat_id TEXT, role TEXT, content TEXT, meta TEXT, ts TEXT);")
        conn.execute("INSERT INTO chats (id,title) VALUES ('c1','老会话')")
        conn.commit()
        conn.close()
        store = ChatStore(path)
        self.assertEqual(store.session("c1"), {"id": "", "agent": ""})
        store.set_session("c1", "ses_new", "gpt-5")
        self.assertEqual(store.session("c1")["id"], "ses_new")


if __name__ == "__main__":
    unittest.main()
