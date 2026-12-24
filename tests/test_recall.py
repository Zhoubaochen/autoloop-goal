"""会话结束 → 沉淀成记忆：单测。"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from autoloop.factory import memory as mem            # noqa: E402
from autoloop.factory import recall                   # noqa: E402
from autoloop.factory.chats import ChatStore          # noqa: E402


class _FakeAgent:
    """假的 svc：只回一段 JSON，够验解析和落库。"""

    def __init__(self, out: str):
        self.out = out
        self.calls = []

    def _agent(self, prompt, cwd, tag, agent=None, timeout=None, **kw):
        self.calls.append({"prompt": prompt, "cwd": cwd, "agent": agent})
        return {"ok": True, "output": self.out, "session": ""}


class RecallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # 记忆库按 home_dir() 落盘，测试必须把它指到临时目录，
        # 否则会写进本机真实记忆库（曾经把测试数据写进去过）。
        self._old_home = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = self.tmp.name
        self.store = ChatStore(Path(self.tmp.name) / "chat.sqlite3")

    def tearDown(self):
        try:
            self.store._conn.close()   # Windows 上不关句柄，临时目录删不掉
        except Exception:  # noqa: BLE001
            pass
        if self._old_home is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old_home
        self.tmp.cleanup()

    def _chat(self, n=4, age=3600):
        c = self.store.create(title="t", agent="mockagent", actor="王博")
        for i in range(n):
            body = f"第{i}句：这个项目的测试命令是 pytest -q，分支用 feat_softfactory，端口 4200。"
            self.store.append(c["id"], "user" if i % 2 == 0 else "bot", body, by="王博")
        # 把时间戳往回拨，模拟「半小时没人说话」
        old = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - age))
        self.store._conn.execute("UPDATE messages SET ts=? WHERE chat_id=?",
                                 (old, c["id"]))
        self.store._conn.execute("UPDATE chats SET updated=? WHERE id=?", (old, c["id"]))
        self.store._conn.commit()
        return c["id"]

    def test_fresh_chat_is_not_due(self):
        c = self.store.create(title="t", actor="王博")
        self.store.append(c["id"], "user", "刚说的一句话", by="王博")
        self.assertIsNone(recall.window(self.store, c["id"]))

    def test_idle_chat_is_due_once(self):
        cid = self._chat()
        win = recall.window(self.store, cid)
        self.assertIsNotNone(win)
        self.assertEqual(win["end_id"], self.store.last_id(cid))
        # 水位推上去之后就不该再抽一遍
        self.store.mark_seg_end(cid, win["end_id"])
        self.assertIsNone(recall.window(self.store, cid))

    def test_extract_writes_memory_and_advances_watermark(self):
        cid = self._chat()
        fake = _FakeAgent('```json\n{"items":[{"scope":"me","key":"称呼","value":"以后叫我老王"},'
                          '{"scope":"project","key":"跑测试","value":"pytest -q"}]}\n```')
        out = recall.extract(fake, self.store, cid, agent="mockagent", actor="王博")
        self.assertTrue(out["ok"])
        self.assertEqual(len(out["items"]), 1)          # 没项目，project 那条直接丢
        self.assertEqual([r["key"] for r in mem.listing(actor="王博")], ["称呼"])
        self.assertEqual(self.store.seg_end_id(cid), self.store.last_id(cid))

    def test_extract_keeps_watermark_when_agent_fails(self):
        cid = self._chat()
        class Boom(_FakeAgent):
            pass
        boom = Boom("")
        boom._agent = lambda *a, **k: {"ok": False, "error": "没登录"}
        out = recall.extract(boom, self.store, cid)
        self.assertFalse(out["ok"])
        self.assertEqual(self.store.seg_end_id(cid), 0)   # 下次还该重试

    def test_parse_tolerates_sloppy_output(self):
        self.assertEqual(recall._parse_items("好的：\n[{\"key\":\"a\",\"value\":\"b\"}]"),
                         [{"scope": "me", "key": "a", "value": "b"}])
        self.assertEqual(recall._parse_items("看不懂"), [])
        self.assertEqual(recall._parse_items('{"items":[{"key":"","value":"x"}]}'), [])

    def test_force_ignores_idle(self):
        c = self.store.create(title="t", actor="王博")
        for i in range(4):
            self.store.append(c["id"], "user" if i % 2 == 0 else "bot",
                              "端口是 4200，分支 feat_softfactory，测试命令 pytest -q，别用 unittest。",
                              by="王博")
        self.assertIsNone(recall.window(self.store, c["id"]))
        fake = _FakeAgent('{"items":[]}')
        out = recall.extract(fake, self.store, c["id"], force=True)
        self.assertTrue(out["ok"])
        self.assertEqual(out["items"], [])
        self.assertTrue(fake.calls)

    def test_short_chat_does_not_call_agent(self):
        """一两句来回不算一段，连 Agent 都不用叫——非必要不新增。"""
        c = self.store.create(title="t", actor="王博")
        self.store.append(c["id"], "user", "现在几点", by="王博")
        self.store.append(c["id"], "bot", "十点", by="王博")
        fake = _FakeAgent('{"items":[{"scope":"me","key":"时间","value":"十点"}]}')
        out = recall.extract(fake, self.store, c["id"], force=True)
        self.assertTrue(out["ok"])
        self.assertEqual(out["items"], [])
        self.assertEqual(fake.calls, [])                      # 压根没调 Agent
        self.assertEqual(self.store.seg_end_id(c["id"]), self.store.last_id(c["id"]))

    def test_trivial_items_are_dropped(self):
        """模型硬凑的流水账必须被挡在库外，不许变成「记忆」。"""
        cid = self._chat(n=6)
        fake = _FakeAgent('{"items":['
                          '{"scope":"me","key":"本次进展","value":"本次已经改完三个文件"},'
                          '{"scope":"me","key":"备注","value":"一些杂项内容放在这里"},'
                          '{"scope":"me","key":"x","value":"短"},'
                          '{"scope":"me","key":"跑测试","value":"pytest -q"}]}')
        out = recall.extract(fake, self.store, cid, agent="mockagent", actor="王博")
        self.assertEqual([r["key"] for r in out["items"]], ["跑测试"])
        self.assertEqual(len(out["dropped"]), 3)
        self.assertEqual([r["key"] for r in mem.listing(actor="王博")], ["跑测试"])

    def test_same_fact_is_not_written_twice(self):
        """同样的 key+value 再来一遍，不重复入库。"""
        mem.put("me", "王博", "跑测试", "pytest -q", actor="王博")
        cid = self._chat(n=6)
        fake = _FakeAgent('{"items":[{"scope":"me","key":"跑测试","value":"pytest -q"}]}')
        out = recall.extract(fake, self.store, cid, agent="mockagent", actor="王博")
        self.assertEqual(out["items"], [])
        self.assertEqual(out["dropped"][0]["why"], "already_known")
        self.assertEqual(len(mem.listing(actor="王博")), 1)

    def test_nothing_worth_remembering_is_fine(self):
        """抽出来是空，本来就是正常结果。"""
        cid = self._chat(n=6)
        fake = _FakeAgent('{"items":[]}')
        out = recall.extract(fake, self.store, cid, agent="mockagent", actor="王博")
        self.assertTrue(out["ok"])
        self.assertEqual(out["items"], [])
        self.assertEqual(mem.listing(actor="王博"), [])
        self.assertEqual(self.store.seg_end_id(cid), self.store.last_id(cid))

    def test_prompt_tells_agent_empty_is_normal(self):
        text = recall._prompt("我：随便聊聊\n你：好", False)
        self.assertIn("items", text)
        self.assertIn("宁可不记", text)
        self.assertIn("大多数会话", text)


if __name__ == "__main__":
    unittest.main()
