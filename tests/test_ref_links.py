"""正文里的 @引用 要就地变成能点开的链接。

这条断言是补坑用的：0.22.144 之前 @gitee:i:XXX 只是一串字，人想跳到源站只能
去底下那张对象卡里找；而卡片本身在列表页/别人嘴里复述的话里根本没有。
"""
import unittest
from pathlib import Path

CHAT = Path(__file__).resolve().parents[1] / "autoloop" / "templates" / "chat.html"


class RefLinkTest(unittest.TestCase):
    def setUp(self):
        self.html = CHAT.read_text("utf-8")

    def test_inline_refs_become_links(self):
        self.assertIn("function linkRefsIn", self.html)
        self.assertIn("a.className = 'm-ref'", self.html)
        # 新标签打开：点在正文里，不能把会话页自己顶掉
        self.assertIn("a.target = '_blank'", self.html)

    def test_both_roles_and_stream_are_wired(self):
        # 人和 Agent 的消息都走 msgNode；流式答完那条要单独补一次
        self.assertIn("linkRefs(el, text, pm.refs)", self.html)
        self.assertIn("linkRefs(node, got, ev.refs || null)", self.html)

    def test_resolve_happens_after_connector_list(self):
        # 连接器清单还没到时 connOf() 全是 null，先筛会把外部引用整条丢掉——
        # 顺序必须是 loadMent() 之后再筛。
        seg = self.html.split("function resolveRefs")[1].split("function renderRefCards")[0]
        self.assertLess(seg.index("loadMent()"), seg.index("connOf(tok)"))

    def test_code_and_links_are_left_alone(self):
        # Agent 回答里自己写的 md 链接、代码块里的 @ 不能被误伤
        seg = self.html.split("function linkRefsIn")[1].split("function linkRefs")[0]
        self.assertIn("A|CODE|PRE|MARK", seg)


if __name__ == "__main__":
    unittest.main()
