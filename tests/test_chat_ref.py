"""@会话 引用：能选到、能解析成链接、点开才现拉正文（手动刷新，不自动跟随）。

0.22.146 之前 @ 菜单里只有目标/任务/项目/待办，想指「上次那段会话」只能靠人
翻列表再复制标题，正文也拿不过来。
"""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHAT = ROOT / "autoloop" / "templates" / "chat.html"
WEB = ROOT / "autoloop" / "factory" / "web.py"


class ChatRefTest(unittest.TestCase):
    def setUp(self):
        self.html = CHAT.read_text("utf-8")
        self.py = WEB.read_text("utf-8")

    def test_backend_knows_session_kind(self):
        self.assertIn('"会话": "chat"', self.py)
        self.assertIn('"chat": "会话"', self.py)
        # 引用行的 url 指的是会话页深链接，不是别的页面
        self.assertIn('url = "/factory/chat?c=" + key', self.py)

    def test_session_ref_only_when_visible(self):
        # 越权读别人会话是最不能出的问题：解析前先按左栏同一个判据过一遍
        self.assertIn("def _chat_visible", self.py)
        seg = self.py.split("def _internal_ref_object")[1].split("def api_chat_mentions_resolve")[0]
        self.assertIn("_chat_visible(key)", seg)

    def test_peek_endpoint_pulls_on_demand(self):
        self.assertIn('/api/chats/<cid>/peek', self.py)
        seg = self.py.split("def api_chat_peek")[1].split("def _goal_card")[0]
        self.assertIn("_chat_visible(cid)", seg)
        self.assertIn("messages(cid, limit=limit)", seg)

    def test_frontend_has_session_category(self):
        self.assertIn("chat:'会话'", self.html)
        self.assertIn("{kind:'chat', zh:'会话', en:'Chats'}", self.html)
        # 会话插 id：标题里带空格冒号会把 token 切断
        self.assertIn("t.kind === 'chat'", self.html)

    def test_card_pulls_only_on_click(self):
        seg = self.html.split("function sessionRefLine")[1].split("function badRefLine")[0]
        # 展开才拉、刷新复用同一个接口，没有定时器也没有轮询
        self.assertIn("if (open) pull();", seg)
        self.assertIn("'刷新'", seg)
        self.assertNotIn("setInterval", seg)
        self.assertNotIn("setTimeout", seg)

    def test_quoted_thread_renders_as_dialog(self):
        # 引用来的那段要按对话摆：人说右、Agent 说左，Agent 的话按 md 渲染。
        # 平铺成一行文字会让人分不清谁说的，也没法看表格和列表。
        seg = self.html.split("function sessionRefLine")[1].split("function badRefLine")[0]
        self.assertIn("ch-sref-thread", seg)
        self.assertIn("'smsg ' + (mine ? 'me' : 'bot')", seg)
        self.assertIn("mdRender(m.text", seg)
        self.assertIn(".ch-sref-thread{", self.html)
        self.assertIn(".smsg.me{align-self:flex-end", self.html)

    def test_mention_menu_reloads_each_time(self):
        # 刚建的会话要当场能 @ 到：菜单打开时重拉清单，而不是整页只拉一次。
        # 但同一个菜单里每敲一个字都打接口没必要，3 秒内复用上一次。
        self.assertIn("function loadMent(force)", self.html)
        self.assertIn("loadMent(true).then", self.html)
        seg = self.html.split("function loadMent(force)")[1].split("function ")[0]
        self.assertIn("< 3000", seg)
        self.assertIn("MENT.at = Date.now()", seg)


if __name__ == "__main__":
    unittest.main()
