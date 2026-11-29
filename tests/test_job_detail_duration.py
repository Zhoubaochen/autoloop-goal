"""执行记录详情：每轮耗时 + 整链总耗时，回执块可折叠但不丢。"""

import json
import os
import tempfile
import unittest
from pathlib import Path

from autoloop.authkey import hash_token


class DurTextTest(unittest.TestCase):
    def test_formats(self):
        from autoloop.webapp import _dur_text
        self.assertEqual(_dur_text(None), "-")
        self.assertEqual(_dur_text(0), "0 秒")
        self.assertEqual(_dur_text(45), "45 秒")
        self.assertEqual(_dur_text(192), "3 分 12 秒")
        self.assertEqual(_dur_text(180), "3 分")
        self.assertEqual(_dur_text(3900), "1 小时 5 分")
        self.assertEqual(_dur_text(3600), "1 小时")
        self.assertEqual(_dur_text(90000), "1 天 1 小时")


class AgentSecondsTest(unittest.TestCase):
    """耗时口径：请求 Agent → 拿到响应，不含排队/等拍板。"""

    def test_uses_run_sec_and_ignores_waiting(self):
        from autoloop import clock
        from autoloop.webapp import _agent_sec
        now = clock.now()
        old = {"run_sec": 3.2, "status": "waiting",
               "created": "2020-01-01T00:00:00+08:00"}
        self.assertAlmostEqual(_agent_sec(old, now), 3.2)

    def test_running_counts_from_started(self):
        from autoloop import clock
        from autoloop.webapp import _agent_sec
        now = clock.now()
        started = clock.now_iso()
        row = {"run_sec": -1, "status": "running", "started": started}
        self.assertLess(_agent_sec(row, now), 5)

    def test_old_record_without_run_sec_is_unknown(self):
        from autoloop import clock
        from autoloop.webapp import _agent_sec
        row = {"run_sec": -1, "status": "done",
               "created": "2020-01-01T00:00:00+08:00"}
        self.assertIsNone(_agent_sec(row, clock.now()))


class JobDetailDurationTest(unittest.TestCase):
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
            "name": "timed", "when": {"sources": ["http"], "types": ["ui.test"]},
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

    def test_detail_has_per_round_and_total_duration(self):
        c = self._client()
        h = {"Authorization": "Bearer " + self.MAIN}
        r = c.post("/v1/events", json={"type": "ui.test", "object": "o"}, headers=h)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        job_id = r.get_json()["event_id"]
        # 事件 id 不是任务 id，按规则查列表拿任务
        jobs = c.get("/api/jobs", headers=h).get_json()["jobs"]
        self.assertTrue(jobs, "事件应该派出任务")
        # 没有后台 worker，手动走一遍「领活 → 交回执」，让耗时被记录
        from autoloop.protocol import Receipt
        claimed = self.kernel.claim_job()
        self.assertIsNotNone(claimed)
        self.kernel.submit_receipt(Receipt(job_id=claimed.id, ok=True,
                                           reply="ok", output="ok"))
        detail = c.get("/api/jobs/" + jobs[0]["id"], headers=h).get_json()
        self.assertIn("chain_total_text", detail)
        self.assertIn("chain_open", detail)
        rounds = detail["chain_jobs"]
        self.assertGreaterEqual(len(rounds), 1)
        for x in rounds:
            self.assertIn("dur_sec", x)
            self.assertIn("dur_text", x)
            self.assertTrue(x["dur_text"])
        self.assertTrue(detail["chain_total_text"])
        # 拿到响应后耗时就定住了：等 2 秒再查不能变大（等拍板/等待不算）
        first = detail["chain_jobs"][0]["dur_sec"]
        self.assertIsNotNone(first)
        import time as _t
        _t.sleep(2)
        again = c.get("/api/jobs/" + jobs[0]["id"], headers=h).get_json()
        self.assertEqual(again["chain_jobs"][0]["dur_sec"], first)

    def test_console_view_and_download(self):
        """执行日志要能直接读，也要能下载完整文件（页面只取尾部 50000 字符）。"""
        from autoloop.agent import console_path

        c = self._client()
        h = {"Authorization": "Bearer " + self.MAIN}
        c.post("/v1/events", json={"type": "ui.test", "object": "o"}, headers=h)
        jobs = c.get("/api/jobs", headers=h).get_json()["jobs"]
        self.assertTrue(jobs)
        job_id = jobs[0]["id"]
        cp = console_path(job_id)
        cp.parent.mkdir(parents=True, exist_ok=True)
        cp.write_text("$ icode run '检查'\n第一行输出\n[stderr] 第二行错误\n",
                      encoding="utf-8")

        detail = c.get("/api/jobs/" + job_id, headers=h).get_json()
        self.assertTrue(detail["chain_jobs"][0]["console_file"])

        view = c.get("/api/jobs/" + job_id + "/console", headers=h)
        self.assertEqual(view.status_code, 200, view.get_data(as_text=True))
        body = view.get_json()
        self.assertTrue(body["ok"])
        self.assertIn("第一行输出", body["content"])
        self.assertIn("[stderr] 第二行错误", body["content"])
        self.assertFalse(body["truncated"])

        download = c.get("/api/jobs/" + job_id + "/console.txt", headers=h)
        self.assertEqual(download.status_code, 200, download.get_data(as_text=True))
        self.assertIn("attachment", download.headers.get("Content-Disposition", ""))
        self.assertEqual(download.get_data(as_text=True),
                         cp.read_text(encoding="utf-8"))
        download.close()

    def test_template_has_standalone_execution_log(self):
        """执行日志要从「技术细节」里提出来，默认折叠、手动刷新、可下载。"""
        from ui_source import ui
        html = ui()
        self.assertIn("执行日志 <span class=\"muted\"", html)
        self.assertIn("iCode 运行输出", html)
        self.assertIn("下载完整日志", html)
        self.assertIn("/console.txt", html)
        self.assertIn("手动刷新", html)

    def test_detail_exposes_open_cards_of_this_chain(self):
        """执行记录详情页要能直接拍板：接口必须带出这条链上还没答的卡片。"""
        c = self._client()
        h = {"Authorization": "Bearer " + self.MAIN}
        c.post("/v1/events", json={"type": "ui.test", "object": "o"}, headers=h)
        jobs = c.get("/api/jobs", headers=h).get_json()["jobs"]
        self.assertTrue(jobs)
        from autoloop.kernel import Card
        from autoloop import clock
        job = self.kernel.jobs[jobs[0]["id"]]
        card = Card(id="card-detail-1", job_id=job.id, title="确认继续？",
                    text="详情页直接答", options=["继续", "停"], key="k",
                    created=clock.now_iso())
        self.kernel.cards[card.id] = card
        detail = c.get("/api/jobs/" + job.id, headers=h).get_json()
        self.assertEqual([x["id"] for x in detail["open_cards"]], ["card-detail-1"])
        self.assertEqual(detail["open_cards"][0]["options"], ["继续", "停"])
        # 别的任务的卡片不能串进来
        other = Card(id="card-other", job_id="other-job", title="别人的",
                     text="", options=[], key="k", created=clock.now_iso())
        self.kernel.cards[other.id] = other
        again = c.get("/api/jobs/" + job.id, headers=h).get_json()
        self.assertNotIn("card-other", [x["id"] for x in again["open_cards"]])

    def test_template_keeps_receipt_in_fold(self):
        from ui_source import ui
        html = ui()
        self.assertIn("查看原始响应", html)
        self.assertIn("respcard", html)
        self.assertIn("含回执", html)
        self.assertIn("chain_total_text", html)
        self.assertIn("耗时 ", html)
        self.assertNotIn("回执块已隐藏", html)

    def test_template_has_detail_answer_and_card_chain(self):
        from ui_source import ui
        html = ui()
        # 详情页拍板：单独前缀，避免和待拍板页的输入框抢 id
        self.assertIn("待你拍板", html)
        self.assertIn("jdans_", html)
        self.assertIn("if(from === 'detail' && OPEN_JOB_ID) viewJob(OPEN_JOB_ID)", html)
        # 待拍板页卡片底部的执行链默认展开，并在插入后主动加载
        self.assertIn("查看执行链详情", html)
        self.assertIn("loadCardChain", html)
        self.assertIn('open ontoggle="loadCardChain(this)"', html)
        self.assertIn("details.cardchain[open]", html)
        self.assertIn("return roundBlock(x, false)", html)
        # 「允许试跑」勾选值不能被 applyMode 改回去
        self.assertIn("checked = !!w.manual || mode !== 'cron'", html)
        self.assertNotIn("checked = (mode !== 'cron')", html)


if __name__ == "__main__":
    unittest.main()
