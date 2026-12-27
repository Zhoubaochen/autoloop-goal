"""@会话 引用要能真的读进来，父子会话要留得住。

0.22.148 之前：引用卡只有 id + 链接，Agent 收到的也只是 `@会话:<id>` 这串字，
让它「总结一下这段」只能编；子会话也没有 parent，发起完就各说各的。
"""
import tempfile
import unittest
from pathlib import Path

from autoloop.factory import chatref
from autoloop.factory.chats import ChatStore

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "autoloop" / "factory" / "web.py"


class ChatRefContextTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ChatStore(Path(self.tmp.name) / "chat.sqlite3")
        self._old_store = chatref._store
        chatref._store = lambda: self.store
        self.chat = self.store.create(title="台账 git提交", actor="local")
        self.cid = self.chat["id"]
        self.store.append(self.cid, "user", "把 git提交 的台账读出来", by="小周")
        self.store.append(self.cid, "bot", "已完成，产出 artifacts/autoloop-ui/洞察.html")

    def tearDown(self):
        chatref._store = self._old_store
        self.store._conn.close()   # Windows 上不关连接，临时目录删不掉（WAL 文件还开着）
        self.tmp.cleanup()

    def test_prompt_gets_real_content(self):
        lines = chatref.context_lines(f"@会话:{self.cid} 给它总结一下", actor="local")
        text = "\n".join(lines)
        # 谁说的、说了什么都要在：只给 id 的提示词等于让模型凭标题猜
        self.assertIn("把 git提交 的台账读出来", text)
        self.assertIn("已完成，产出", text)
        self.assertIn("小周", text)
        self.assertIn("台账 git提交", text)

    def test_other_people_chats_stay_closed(self):
        # @引用 不能变成越权读别人会话：判据跟左栏列表一致
        lines = chatref.context_lines(f"@会话:{self.cid} 总结", actor="someone-else")
        self.assertIn("打不开", "\n".join(lines))

    def test_no_ref_no_context(self):
        self.assertEqual(chatref.context_lines("随便问一句", actor="local"), [])

    def test_sub_chat_keeps_parent(self):
        sub = self.store.create(title="", actor="local", parent="c" + "0" * 12)
        self.assertEqual(self.store.get(sub["id"])["parent"], "c" + "0" * 12)
        # 老库补列：parent 列必须在 schema 里，不然 create 直接炸
        cols = {r[1] for r in self.store._conn.execute("PRAGMA table_info(chats)")}
        self.assertIn("parent", cols)

    def test_peek_returns_meta(self):
        # 引用来的那段也要带 meta：不然展开只剩一句话，引用回复和交付物卡都没了
        src = WEB.read_text("utf-8")
        seg = src.split("def api_chat_peek")[1].split("def _goal_card")[0]
        self.assertIn('"meta": str(m.get("meta")', seg)

    def test_create_chat_accepts_parent(self):
        src = WEB.read_text("utf-8")
        seg = src.split("def api_chat_create")[1].split("@bp.post")[0]
        self.assertIn('payload.get("parent")', seg)
        self.assertIn("_chat_visible(parent)", seg)


if __name__ == "__main__":
    unittest.main()
