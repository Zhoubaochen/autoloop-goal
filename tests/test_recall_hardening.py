"""0.22.96 那批硬化：跨进程抢占、@ 引用进记录、沉淀结果可见、相关性召回、过期标注。"""
from __future__ import annotations

import json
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
    def __init__(self, out: str):
        self.out = out
        self.calls = []

    def _agent(self, prompt, cwd, tag, agent=None, timeout=None, **kw):
        self.calls.append({"prompt": prompt, "cwd": cwd})
        return {"ok": True, "output": self.out, "session": ""}


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = self.tmp.name
        self.store = ChatStore(Path(self.tmp.name) / "chat.sqlite3")

    def tearDown(self):
        try:
            self.store._conn.close()
        except Exception:  # noqa: BLE001
            pass
        if self._old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old
        self.tmp.cleanup()

    def _chat(self, n=4, age=3600, body=None):
        c = self.store.create(title="t", agent="mockagent", actor="王博")
        for i in range(n):
            text = body or f"第{i}句：这个项目测试用 pytest -q，分支 feat_softfactory，端口 4200。"
            self.store.append(c["id"], "user" if i % 2 == 0 else "bot", text, by="王博")
        old = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - age))
        self.store._conn.execute("UPDATE messages SET ts=? WHERE chat_id=?", (old, c["id"]))
        self.store._conn.execute("UPDATE chats SET updated=? WHERE id=?", (old, c["id"]))
        self.store._conn.commit()
        return c["id"]


class ClaimTest(_Base):
    """同一段只许一个进程抽：锁在库里，不在进程里的 set。"""

    def test_second_claim_is_refused_until_release(self):
        cid = self._chat()
        self.assertTrue(self.store.claim_recall(cid, 4))
        self.assertFalse(self.store.claim_recall(cid, 4))
        self.store.release_recall(cid, 4)
        self.assertTrue(self.store.claim_recall(cid, 4))

    def test_dead_claim_expires_by_ttl(self):
        cid = self._chat()
        self.assertTrue(self.store.claim_recall(cid, 4))
        # 假装这行是 40 分钟前写的：进程被 kill 掉时行不会自己消失
        self.store._conn.execute("UPDATE recall_claims SET at=?", (time.time() - 2400,))
        self.store._conn.commit()
        self.assertTrue(self.store.claim_recall(cid, 4))

    def test_different_segment_can_be_claimed(self):
        cid = self._chat()
        self.assertTrue(self.store.claim_recall(cid, 4))
        self.assertTrue(self.store.claim_recall(cid, 9))

    def test_kick_refuses_when_another_holder_exists(self):
        cid = self._chat()
        self.store.claim_recall(cid, self.store.messages(cid)[-1]["id"])
        self.assertFalse(recall.kick(_FakeAgent('{"items":[]}'), self.store, cid))

    def test_kick_refuses_when_nothing_to_do(self):
        c = self.store.create(title="t", actor="王博")
        self.store.append(c["id"], "user", "刚说的一句", by="王博")
        self.assertFalse(recall.kick(_FakeAgent('{"items":[]}'), self.store, c["id"]))


class TranscriptRefsTest(unittest.TestCase):
    """@ 过的工单/目标要进记录，否则抽不出「这个项目在做什么」。"""

    def test_refs_are_appended(self):
        meta = json.dumps({"line": "查了工单", "refs": {"objects": [
            {"kind": "ticket", "key": "T-1", "label": "登录页报错"}]}}, ensure_ascii=False)
        text = recall._transcript([{"role": "bot", "content": "看过了", "meta": meta}])
        self.assertIn("登录页报错", text)

    def test_plain_meta_is_ignored(self):
        text = recall._transcript([{"role": "user", "content": "hi", "meta": "做了 1 件事"}])
        self.assertEqual(text, "我：hi")

    def test_broken_meta_does_not_raise(self):
        text = recall._transcript([{"role": "bot", "content": "x", "meta": "{不是 json"}])
        self.assertIn("你：x", text)

    def test_at_most_three_refs(self):
        objs = [{"kind": "ticket", "key": f"T-{i}", "label": f"单{i}"} for i in range(6)]
        meta = json.dumps({"refs": {"objects": objs}}, ensure_ascii=False)
        text = recall._transcript([{"role": "bot", "content": "x", "meta": meta}])
        self.assertIn("单0", text)
        self.assertIn("单2", text)
        self.assertNotIn("单3", text)


class RecallInfoTest(_Base):
    """沉淀结果要能被抽屉读到，而不是只在后台日志里。"""

    def test_items_and_dropped_are_stored(self):
        cid = self._chat()
        out = json.dumps({"items": [
            {"scope": "project", "key": "测试命令", "value": "pytest -q"},
            {"scope": "me", "key": "备注", "value": "一些没什么用的东西"}]},
            ensure_ascii=False)
        svc = _FakeAgent(out)
        got = recall.extract(svc, self.store, cid, agent="mockagent",
                             pid="p1", actor="王博", force=True)
        self.assertTrue(got["ok"])
        info = self.store.recall_info(cid)
        self.assertTrue(info.get("at"))
        self.assertEqual([i["key"] for i in info["items"]], ["测试命令"])
        self.assertEqual(info["dropped"][0]["key"], "备注")
        self.assertEqual(info["dropped"][0]["why"], "key_vague")

    def test_skip_reason_is_stored(self):
        cid = self._chat(n=2)
        info_svc = _FakeAgent('{"items":[]}')
        recall.extract(info_svc, self.store, cid, force=True)
        info = self.store.recall_info(cid)
        self.assertIn("太短", info.get("skipped") or "")

    def test_failure_is_stored_and_watermark_not_moved(self):
        cid = self._chat()

        class _Boom:
            def _agent(self, *a, **kw):
                return {"ok": False, "error": "agent down"}

        recall.extract(_Boom(), self.store, cid, force=True)
        self.assertEqual(self.store.seg_end_id(cid), 0)
        self.assertIn("agent down", self.store.recall_info(cid).get("error") or "")


class ContextLinesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = self.tmp.name

    def tearDown(self):
        mem.clear_scope("me", "王博")
        mem.clear_scope("project", "p1")
        if self._old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old
        self.tmp.cleanup()

    def test_query_ranks_relevant_first(self):
        mem.put("me", "王博", "称呼", "本名叫王博，以后叫老王", actor="王博")
        mem.put("project", "p1", "测试命令", "pytest -q 跑单测", actor="王博")
        lines = mem.context_lines(actor="王博", pid="p1", query="这个项目跑测试用啥命令")
        self.assertIn("测试命令", lines[1])
        self.assertIn("称呼", "\n".join(lines[2:]))

    def test_stale_is_marked_but_pinned_is_not(self):
        mem.put("me", "王博", "老习惯", "提交前跑一遍 ruff", actor="王博")
        mem.put("me", "王博", "deadline", "12 月底上线", actor="王博", pinned=True)
        old = time.time() - 90 * 86400
        # 单独开一个连接改时间戳再关掉：持有未提交的写事务会让后面 touch 抢不到锁
        conn = mem._conn()
        try:
            conn.execute(
                "UPDATE memory SET updated=?, created=?, used=0 WHERE mkey='老习惯'",
                (old, old))
            conn.commit()
        finally:
            conn.close()
        text = "\n".join(mem.context_lines(actor="王博"))
        self.assertIn("老习惯", text)
        self.assertIn("天前记的", text)
        line = [x for x in text.splitlines() if "deadline" in x][0]
        self.assertNotIn("天前记的", line)


if __name__ == "__main__":
    unittest.main()
