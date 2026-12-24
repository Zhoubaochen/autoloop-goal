"""会话流式回答：一定要发得出去「一段一段的字」和「结束」，且这一轮要收干净。

踩过的坑：0.22.90 把频道整块下线时，顺手删掉了 ``_CHUNK``，但下面按块推送的循环
还在用它。于是每句回答都在「已经落库」之后抛 NameError——正文在库里看得见，页面却
永远停在「正在回答」，``live`` 也永远清不掉（用户看到的是转圈转到底）。
这两条测试就是钉住这件事：流要能走完，live 要能归零。
"""
import json
import os
import tempfile
import unittest
from pathlib import Path

import pytest

# 第二条用例是故意让推送线程崩的：那个线程异常就是被测对象，别当成噪音报出来
pytestmark = pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")


class ChatStreamTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()
        (self.home / "config.json").write_text(json.dumps({
            "agents": {"fake": {"use": "icode", "binary": [], "timeout": 30}},
            "channels": {}, "notify": [],
            "hub": {"host": "127.0.0.1", "port": 4188},
        }, ensure_ascii=False), encoding="utf-8")
        self.old_home = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)

        from autoloop.config import Config
        from autoloop.kernel import Kernel
        from autoloop.store import Store
        from autoloop.sources.http import HttpSource
        from autoloop.webapp import create_app
        self.config = Config.load(self.home / "config.json")
        self.store = Store(self.home / "autoloop.db")
        self.kernel = Kernel(self.config, self.store)
        self.kernel.reload_rules()
        self.app = create_app(HttpSource(self.kernel, self.config, {}))
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()
        from autoloop.factory import assistant, live
        self.assistant, self.live = assistant, live
        self._orig = assistant.handle
        # 真 Agent 不参与：这里只验推送与收尾，回答内容随便给一段够长的
        assistant.handle = lambda *a, **k: {"reply": "洞察写好了：本周 13 单，合并 10 单。" * 3,
                                            "actions": [], "project": "", "ticket": ""}

    def tearDown(self):
        self.assistant.handle = self._orig
        try:
            self.kernel.stop()
        except Exception:
            pass
        try:
            self.store.close()
        except Exception:
            pass
        if self.old_home is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self.old_home

    def _events(self, payload):
        r = self.client.post("/factory/api/assistant/stream", json=payload)
        self.assertEqual(r.status_code, 200)
        out = []
        for line in r.get_data(as_text=True).splitlines():
            if line.startswith("data: "):
                out.append(json.loads(line[6:]))
        return out

    def test_stream_emits_deltas_and_done(self):
        evs = self._events({"text": "做份洞察", "agent": "", "chat": ""})
        kinds = [e.get("type") for e in evs]
        self.assertIn("delta", kinds, "回答要按块推，页面才有逐字生成的观感")
        self.assertEqual(kinds[-1], "done", "最后一定要有 done，否则页面一直转圈")
        text = "".join(e.get("text") or "" for e in evs if e.get("type") == "delta")
        self.assertIn("洞察写好了", text)
        cid = evs[0].get("chat")
        self.assertTrue(cid)
        # 这一轮收干净了：内存里不留「正在回答」
        self.assertIsNone(self.live.get(cid), "结束之后 live 必须清掉，不然永远显示在跑")

    def test_chunk_size_is_defined(self):
        # 0.22.90 删频道时把 _CHUNK 一起删了，按块推送的循环就每句都炸——钉住它
        from autoloop.factory import web
        self.assertGreater(getattr(web, "_CHUNK", 0), 0)

    def test_stream_still_cleans_up_when_push_breaks(self):
        # 推送中途抛异常（比如回答里有东西把队列写挂了）：也要把这一轮收掉
        orig_append = self.live.append

        def boom(cid, text):
            raise RuntimeError("push broke")

        self.live.append = boom
        try:
            r = self.client.post("/factory/api/assistant/stream",
                                 json={"text": "做份洞察", "agent": "", "chat": ""})
            body = r.get_data(as_text=True)
        finally:
            self.live.append = orig_append
        first = [json.loads(x[6:]) for x in body.splitlines() if x.startswith("data: ")]
        self.assertTrue(first)
        cid = first[0].get("chat")
        # 崩在中途也不能把「正在回答」留在内存里，否则页面刷新回来一直转圈
        self.assertIsNone(self.live.get(cid))


if __name__ == "__main__":
    unittest.main()
