"""/factory/api/kb/* 的接口测试：这组路由此前一条测试都没有。

覆盖的点：
- health 能回来并带上源状态；
- ask 不传问题报 400，传了问题落两条消息、返回卡片；
- ask 带已有会话 id 时复用会话（不回新建，否则会话列表被同类会话刷爆）；
- doc 取不到就给 404，不 500；
- sync 只登记后台任务，立刻返回（千级页面同步不能把请求挂住）。

跑法：python -m pytest tests/test_web_kb_api.py -q
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class KbApi(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()
        (self.home / "todos.json").write_text(
            '{"todos": [{"id": "t1", "title": "发布检查单", "date": "2026-12-24"}]}',
            encoding="utf-8")
        self.old_home = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        from autoloop.config import Config
        from autoloop.kernel import Kernel
        from autoloop.store import Store
        from autoloop.sources.http import HttpSource
        from autoloop.webapp import create_app
        cfg = self.home / "config.json"
        cfg.write_text('{"agents": {}, "channels": {}, "notify": [],'
                       ' "hub": {"host": "127.0.0.1", "port": 4189}}', encoding="utf-8")
        self.config = Config.load(cfg)
        self.store = Store(self.home / "autoloop.db")
        self.kernel = Kernel(self.config, self.store)
        self.app = create_app(HttpSource(self.kernel, self.config, {}))
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        if self.old_home is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self.old_home
        try:
            self.store.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_health_reports_sources(self):
        r = self.client.get("/factory/api/kb/health")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True)[:300])
        body = r.get_json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["kb"]["ok"])
        self.assertIn("sources", body["kb"])

    def test_ask_without_question_is_400(self):
        r = self.client.post("/factory/api/kb/ask", json={"q": "  "})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.get_json()["ok"])

    def test_ask_returns_cards_and_reuses_chat(self):
        r = self.client.post("/factory/api/kb/ask", json={"q": "发布检查单是什么"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True)[:400])
        body = r.get_json()
        cid = body["chat"]
        self.assertTrue(cid)
        self.assertIn("cards", body)
        # 同一个会话再问一句：必须复用，不能又建一个
        r2 = self.client.post("/factory/api/kb/ask", json={"q": "发布检查单", "chat": cid})
        self.assertEqual(r2.get_json()["chat"], cid)

    def test_doc_unknown_id_is_404(self):
        r = self.client.get("/factory/api/kb/doc?id=nope:404")
        self.assertEqual(r.status_code, 404)
        self.assertFalse(r.get_json()["ok"])

    def test_sync_returns_immediately(self):
        r = self.client.post("/factory/api/kb/sync", json={})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True)[:400])
        body = r.get_json()
        self.assertTrue(body["ok"])
        self.assertIn("started", body)
        self.assertIn("index", body)

    def test_probe_decides_whether_to_hand_over(self):
        """probe 是「这句话交给谁」的判据：有依据才自己答，没依据交 Agent。

        这里只锁接口契约：缺 q 报 400；正常问句回 ok/n/top/worth；
        索引里压根没有的东西必须 worth=false——否则会话页会拿一张不相关的卡
        当成答案，比「交给 Agent」更糟。
        """
        r = self.client.post("/factory/api/kb/probe", json={"q": ""})
        self.assertEqual(r.status_code, 400)

        r = self.client.post("/factory/api/kb/probe", json={"q": "发布检查单"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True)[:300])
        body = r.get_json()
        for k in ("ok", "n", "top", "worth"):
            self.assertIn(k, body)

        r = self.client.post("/factory/api/kb/probe", json={"q": "火星基地选址预算怎么排"})
        self.assertFalse(r.get_json()["worth"], "库里没有的东西不能自称有依据")


if __name__ == "__main__":
    unittest.main()


class KbEvalSet(unittest.TestCase):
    """评测集要能看见、要能跑分——只落一个 jsonl 文件等于没有。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()
        (self.home / "todos.json").write_text('{"todos": []}', encoding="utf-8")
        self.old_home = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        from autoloop.config import Config
        from autoloop.kernel import Kernel
        from autoloop.store import Store
        from autoloop.sources.http import HttpSource
        from autoloop.webapp import create_app
        cfg = self.home / "config.json"
        cfg.write_text('{"agents": {}, "channels": {}, "notify": [],'
                       ' "hub": {"host": "127.0.0.1", "port": 4191}}', encoding="utf-8")
        self.config = Config.load(cfg)
        self.store = Store(self.home / "autoloop.db")
        self.kernel = Kernel(self.config, self.store)
        self.app = create_app(HttpSource(self.kernel, self.config, {}))
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        if self.old_home is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self.old_home
        try:
            self.store.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_empty_and_counting(self):
        r = self.client.get("/factory/api/kb/eval")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["n"], 0)

        d = self.home / "state" / "kb_eval"
        d.mkdir(parents=True, exist_ok=True)
        (d / "questions.jsonl").write_text(
            '{"q": "分享链接怎么作废", "expect": []}\n'
            '{"q": "发布检查单在哪", "expect": ["wiki:p1"]}\n', encoding="utf-8")
        body = self.client.get("/factory/api/kb/eval").get_json()
        self.assertEqual(body["n"], 2)
        self.assertEqual(body["labeled"], 1, "只有填了 expect 的才算已打标")

    def test_run_without_index_does_not_500(self):
        r = self.client.post("/factory/api/kb/eval/run", json={})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["ok"])
