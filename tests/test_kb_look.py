"""检索这条链的口径：一次检索、两处一致、没命中要说出来。

以前的问题：
- probe 和 context 各查一遍、各有一套阈值，于是「提示说有依据、下面却没有卡片」；
- 没命中时给 Agent 空字符串，Agent 分不清「没查」和「查了没有」，照样凭自己知识
  自信作答，读的人看不出这句没有出处。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from autoloop.factory.kb import Knowledge
from autoloop.factory.knowledge.base import Hit


def _kb(tmp_path, hits, monkeypatch=None):
    kb = Knowledge(str(tmp_path))
    calls = {"n": 0}

    def fake(q, limit=5, pid=""):
        calls["n"] += 1
        return {"hits": list(hits), "route": "t", "alias": []}

    kb._search = fake
    kb._body = lambda h, n=0: "正文：%s" % h.title
    kb.calls = calls
    return kb


class Look(unittest.TestCase):
    def test_one_retrieval_for_both_questions(self):
        kb = _kb(Path(tempfile.mkdtemp()),
                 [Hit(id="wiki:1", source="wiki", title="作废流程", snippet="s",
                      score=0.82, meta={"kind": "wiki"})])
        got = kb.look("作废")
        self.assertTrue(got["worth"])
        self.assertFalse(got["miss"])
        self.assertEqual([c["id"] for c in got["cards"]], ["wiki:1"])
        self.assertEqual(kb.calls["n"], 1, "look 内部只能检索一次")

    def test_miss_says_so(self):
        kb = _kb(Path(tempfile.mkdtemp()), [])
        got = kb.look("火星基地选址预算怎么排")
        self.assertTrue(got["miss"])
        self.assertFalse(got["worth"])
        self.assertEqual(got["cards"], [])
        self.assertIn("没有找到", got["block"], "没命中必须让 Agent 知道自己没查到")
        self.assertIn("推断", got["block"], "并要求它把推断标出来")

    def test_probe_agrees_with_look(self):
        """同一句话，probe 说「有依据」时 look 一定真给了卡片。"""
        hits = [Hit(id="wiki:1", source="wiki", title="作废流程", snippet="s",
                    score=0.62, meta={"kind": "wiki"}),
                Hit(id="wiki:2", source="wiki", title="分享链接", snippet="s",
                    score=0.58, meta={"kind": "wiki"})]
        kb = _kb(Path(tempfile.mkdtemp()), hits)
        probe = kb.probe("作废")
        look = kb.look("作废")
        self.assertEqual(probe["worth"], bool(look["cards"]))
        self.assertTrue(probe["worth"])
        self.assertEqual(probe["top"], look["top"])
        self.assertEqual(probe["n"], look["n"])

    def test_weak_single_hit_is_not_worth(self):
        kb = _kb(Path(tempfile.mkdtemp()),
                 [Hit(id="wiki:1", source="wiki", title="沾边", snippet="s",
                      score=0.58, meta={"kind": "wiki"})])
        got = kb.look("作废")
        self.assertFalse(got["worth"], "一条弱命中不能自称有依据")


class Terms(unittest.TestCase):
    def test_alias_expands_and_is_discounted(self):
        """「链接怎么废掉」搜不到文档写的「链接失效」，靠词表补上，且排在正主后面。"""
        from autoloop.factory.knowledge import terms as tm
        home = Path(tempfile.mkdtemp())
        tm.add(home, "废掉", ["失效"])
        table = tm.load(home)
        self.assertEqual(tm.lookup(table, "链接怎么废掉"), ["失效"])
        self.assertEqual(tm.lookup(table, "周报模板"), [])

    def test_comment_key_ignored(self):
        from autoloop.factory.knowledge import terms as tm
        home = Path(tempfile.mkdtemp())
        (home / "kb_terms.json").write_text(
            json.dumps({"_comment": "说明", "作废": ["失效"]}), encoding="utf-8")
        self.assertEqual(tm.load(home), {"作废": ["失效"]})


if __name__ == "__main__":
    unittest.main()
