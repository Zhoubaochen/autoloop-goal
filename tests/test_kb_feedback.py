"""检索失败闭环：记什么、怎么归、批准后落到哪。

这里锁的是「自动运转」的四条硬约束：
- 换个说法重问同一件事，要能并回同一组（否则永远凑不够次数）；
- 只问过一两次的问题不许冒出来打扰人；
- 一次巡检最多三条，没有就一个字都不发；
- 批准必须真的改到东西（词表 / 待办 / 评测集），不是只改状态。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from autoloop.factory import kb_feedback as fb
from autoloop.factory.knowledge.base import Hit


class FakeRetriever:
    """宽松检索的替身：只回答「有没有相近的东西」。"""

    def __init__(self, hits):
        self.hits = hits

    def search(self, q, limit=8, **_):
        return {"hits": list(self.hits)}


def _serve(home, q, n=0, top=0.0, chat="c1"):
    fb.log(home, {"kind": "serve", "q": q, "n": n, "top": top, "chat": chat})


class Feedback(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        (self.home / "state").mkdir(parents=True, exist_ok=True)

    def test_same_meaning_grouped(self):
        _serve(self.home, "分享链接怎么作废")
        _serve(self.home, "分享链接作废流程")
        got = fb.scan(self.home)
        self.assertEqual(len(got["actions"]), 1, got["actions"])
        self.assertEqual(got["actions"][0]["count"], 2)

    def test_different_questions_not_grouped(self):
        _serve(self.home, "分享链接怎么作废")
        _serve(self.home, "周报模板在哪")
        self.assertEqual(fb.scan(self.home)["actions"], [])

    def test_single_mention_is_ignored(self):
        _serve(self.home, "火星基地选址")
        self.assertEqual(fb.scan(self.home)["actions"], [])

    def test_missing_doc_vs_missing_term(self):
        """宽松检索一条都捞不到 = 缺文档；捞得到 = 只是说法对不上。"""
        for _ in range(2):
            _serve(self.home, "火星基地选址")
        got = fb.scan(self.home, retriever=FakeRetriever([]))
        self.assertEqual(got["actions"][0]["kind"], "doc")

        home2 = Path(tempfile.mkdtemp())
        for _ in range(2):
            _serve(home2, "链接怎么废掉")
        hit = Hit(id="wiki:1", source="wiki", title="分享链接失效说明",
                  snippet="", score=0.62, meta={"kind": "wiki"})
        got = fb.scan(home2, retriever=FakeRetriever([hit]))
        self.assertEqual(got["actions"][0]["kind"], "term")

    def test_reask_without_any_hit_is_not_eval(self):
        """一次都没命中、只是换了说法重问 → 是库里没有，不赖打分。"""
        for _ in range(2):
            _serve(self.home, "给排水管径怎么算", n=0)
        fb.log(self.home, {"kind": "reask", "q": "给排水管径按什么算"})
        got = fb.scan(self.home, retriever=FakeRetriever([]))
        self.assertEqual(got["actions"][0]["kind"], "doc")

    def test_useless_goes_to_eval(self):
        """给了结果还被点没用 → 是打分/排序问题，进评测集。"""
        for _ in range(2):
            _serve(self.home, "分享链接怎么作废", n=2, top=0.82)
        fb.log(self.home, {"kind": "useless", "q": "分享链接怎么作废", "chat": "c1"})
        got = fb.scan(self.home)
        self.assertEqual(got["actions"][0]["kind"], "eval")

    def test_opened_and_no_complaint_is_quiet(self):
        """点开看过、又没点没用 → 检索够用，不要来打扰。"""
        for _ in range(2):
            _serve(self.home, "分享链接怎么作废", n=2, top=0.82)
        fb.log(self.home, {"kind": "open", "q": "分享链接怎么作废", "id": "wiki:1"})
        self.assertEqual(fb.scan(self.home)["actions"], [])

    def test_at_most_three(self):
        topics = ["火星基地选址", "报销流程怎么走", "服务器迁移窗口",
                  "合同盖章找谁", "年会预算审批", "客户投诉分级"]
        for q in topics:
            for _ in range(2):
                _serve(self.home, q)
        self.assertEqual(len(fb.scan(self.home)["actions"]), fb.MAX_ACTIONS)

    def test_commit_term_writes_terms(self):
        for _ in range(2):
            _serve(self.home, "链接怎么废掉")
        hit = Hit(id="wiki:1", source="wiki", title="分享链接失效说明",
                  snippet="", score=0.62, meta={"kind": "wiki"})
        act = fb.scan(self.home, retriever=FakeRetriever([hit]))["actions"][0]
        fb.commit_action(self.home, act["id"], by="我")
        got = json.loads((self.home / "kb_terms.json").read_text(encoding="utf-8"))
        self.assertIn("链接怎么废掉", got)
        self.assertIn("分享链接失效说明", got["链接怎么废掉"])

    def test_commit_doc_lands_a_todo(self):
        import os
        old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        try:
            for _ in range(2):
                _serve(self.home, "火星基地选址")
            act = fb.scan(self.home, retriever=FakeRetriever([]))["actions"][0]
            fb.commit_action(self.home, act["id"], by="我")
            rows = json.loads((self.home / "todos.json").read_text(encoding="utf-8"))
            self.assertEqual(len(rows["todos"]), 1)
            self.assertIn("火星基地选址", rows["todos"][0]["note"])
        finally:
            if old is None:
                os.environ.pop("AGENT_AUTOLOOP_HOME", None)
            else:
                os.environ["AGENT_AUTOLOOP_HOME"] = old

    def test_commit_eval_appends_question(self):
        for _ in range(2):
            _serve(self.home, "分享链接怎么作废", n=2, top=0.82)
        fb.log(self.home, {"kind": "useless", "q": "分享链接怎么作废"})
        act = fb.scan(self.home)["actions"][0]
        fb.commit_action(self.home, act["id"])
        path = self.home / "state" / "kb_eval" / "questions.jsonl"
        rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
        self.assertEqual(rows[0]["q"], "分享链接怎么作废")

    def test_drop_is_final(self):
        for _ in range(2):
            _serve(self.home, "火星基地选址")
        act = fb.scan(self.home, retriever=FakeRetriever([]))["actions"][0]
        fb.drop_action(self.home, act["id"], by="我")
        self.assertEqual(fb.scan(self.home, retriever=FakeRetriever([]))["actions"], [])

    def test_expire_old_pending(self):
        for _ in range(2):
            _serve(self.home, "火星基地选址")
        done = fb.scan(self.home)
        self.assertEqual(len(done["actions"]), 1)
        n = fb.expire(self.home, days=0, now=__import__("time").time() + 10)
        self.assertEqual(n, 1)

    def test_scan_if_due_once_a_week(self):
        for _ in range(2):
            _serve(self.home, "火星基地选址")
        first = fb.scan_if_due(self.home, retriever=FakeRetriever([]))
        self.assertTrue(first["due"])
        second = fb.scan_if_due(self.home, retriever=FakeRetriever([]))
        self.assertFalse(second["due"], "一周内不该再跑一次")


if __name__ == "__main__":
    unittest.main()
