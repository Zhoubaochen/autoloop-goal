"""拍板人留痕：卡片记姓名/IP，详情、拍板记录、首页统计、导出都对齐。"""

import json
import os
import tempfile
import unittest
from pathlib import Path

from autoloop.authkey import hash_token


class AnswererTraceTest(unittest.TestCase):
    MAIN = "main-token-32-chars-abcdefghijkl"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self._old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        (self.home / "config.json").write_text(json.dumps({
            "agents": {"fake": {"use": "command",
                                "command": ["python3", "-c", "print('ok')"]}},
            "hub": {"host": "127.0.0.1", "port": 4328},
            "channels": {"desktop": {"use": "desktop"}}, "notify": [],
        }), encoding="utf-8")
        (self.home / "rules.json").write_text(json.dumps({"rules": [{
            "name": "trace", "when": {"sources": ["http"], "types": ["ui.test"]},
            "prompt": "处理 {object}", "agent": "fake",
        }]}), encoding="utf-8")

    def tearDown(self):
        if self._old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old
        self.tmp.cleanup()

    def _client(self):
        try:
            from flask import Flask  # noqa: F401
        except ImportError:
            self.skipTest("没装 flask")
        from autoloop.config import Config
        from autoloop.kernel import Kernel
        from autoloop.store import Store
        from autoloop.webapp import create_app

        cfg = Config.load(self.home / "config.json")
        cfg.require_auth = True
        kernel = Kernel(cfg, Store(self.home / "autoloop.db"))
        self.kernel = kernel
        main = self.MAIN

        class Src:
            def __init__(self):
                self.kernel = kernel
                self.config = cfg
                self.host = "127.0.0.1"
                self.port = 4328
                self.source_key = ""
                self.owner_key = ""
                self.access_token_hash = hash_token(main)
                self.cli_key = ""

        return create_app(Src()).test_client()

    def _make_answered_job(self, c, h):
        r = c.post("/v1/events", json={"type": "ui.test", "object": "o"}, headers=h)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        job = list(self.kernel.jobs.values())[0]
        from autoloop.kernel import Card
        card = Card(id="card_trace_1", job_id=job.id, title="继续吗",
                    text="确认下一步", options=["继续", "暂停"], key="answer")
        self.kernel._save_card(card)
        new_job = self.kernel.answer_card(card.id, 0,
                                          via={"by": "张三", "ip": "10.1.2.3"})
        self.assertIsNotNone(new_job)
        return job, card

    def test_detail_and_export_show_answerer_and_ip(self):
        c = self._client()
        h = {"Authorization": "Bearer " + self.MAIN}
        job, card = self._make_answered_job(c, h)
        detail = c.get("/api/jobs/" + job.id, headers=h).get_json()
        q = detail["chain_jobs"][0]["questions"][0]
        self.assertEqual(q["answered_by"], "张三")
        self.assertEqual(q["answered_ip"], "10.1.2.3")
        # 第 1 轮带出当时发给 Agent 的 prompt，详情页折叠展示
        self.assertTrue(detail["chain_jobs"][0]["prompt"])

        md = c.get("/api/jobs/" + job.id + "/export.md", headers=h).get_data(as_text=True)
        self.assertIn("拍板人：张三", md)
        self.assertIn("IP：10.1.2.3", md)

    def test_answers_and_dashboard_group_by_answerer(self):
        c = self._client()
        h = {"Authorization": "Bearer " + self.MAIN}
        job, card = self._make_answered_job(c, h)
        d = c.get("/api/answers", headers=h).get_json()
        self.assertEqual(d["total"], 1)
        self.assertEqual(d["answers"][0]["answered_by"], "张三")
        self.assertEqual(d["answers"][0]["answered_ip"], "10.1.2.3")
        self.assertEqual(d["answers"][0]["rule"], "trace")
        self.assertEqual(d["holders"][0]["name"], "张三")

        dash = c.get("/api/dashboard?days=7", headers=h).get_json()
        self.assertEqual(dash["answerTotal"], 1)
        self.assertEqual(dash["byAnswerer"][0]["name"], "张三")
        self.assertEqual(dash["byAnswerer"][0]["count"], 1)

    def test_template_has_answerer_ui_hooks(self):
        from ui_source import ui
        html = ui()
        for token in ("复制拍板链接", "jtabAnswers", "dashAnswerers",
                      "openAnswererRecords", "pickLinkHolder",
                      "Agent 响应", "含回执", "发给 Agent 的请求",
                      "你选：", "拍板：", "mode: 'merge'"):
            self.assertIn(token, html)
        # 拍板人不再单列 IP 行，导入不再弹「是否覆盖同名规则」
        self.assertNotIn("qa-who", html)
        self.assertNotIn("覆盖同名规则", html)


class LoopbackHostTest(unittest.TestCase):
    def test_loopback_detection(self):
        from autoloop.webapp import _is_loopback_host
        for host in ("127.0.0.1", "127.1.2.3", "localhost", "::1", ""):
            self.assertTrue(_is_loopback_host(host), host)
        for host in ("192.168.1.9", "10.0.0.2", "example.com"):
            self.assertFalse(_is_loopback_host(host), host)
