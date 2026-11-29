"""溯源：触发 IP 全覆盖；Agent 响应全文落盘 + 可下载。"""

import json
import os
import tempfile
import unittest
from pathlib import Path

from autoloop.authkey import hash_token


class _Base(unittest.TestCase):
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
        (self.home / "rules.json").write_text(json.dumps({"rules": [
            {"name": "pick", "when": {"manual": True},
             "prompt": "干活", "agent": "fake"},
            {"name": "push", "when": {"sources": ["http"], "types": ["ui.test"]},
             "prompt": "收事件", "agent": "fake"},
        ]}), encoding="utf-8")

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


class TriggerIpTest(_Base):
    def test_manual_try_records_browser_ip(self):
        c = self._client()
        h = {"Authorization": "Bearer " + self.MAIN}
        r = c.post("/api/rules/pick/try", headers=h)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        job_id = c.get("/api/jobs", headers=h).get_json()["jobs"][0]["id"]
        detail = c.get("/api/jobs/" + job_id, headers=h).get_json()["job"]
        self.assertEqual(detail["via_ip"], "127.0.0.1")
        self.assertEqual(detail["via_by"], "管理员")

    def test_http_push_still_records_ip(self):
        c = self._client()
        h = {"Authorization": "Bearer " + self.MAIN}
        r = c.post("/v1/events", json={"type": "ui.test", "object": "o"},
                   headers=h)
        self.assertEqual(r.status_code, 200)
        job_id = c.get("/api/jobs", headers=h).get_json()["jobs"][0]["id"]
        detail = c.get("/api/jobs/" + job_id, headers=h).get_json()["job"]
        self.assertEqual(detail["via_ip"], "127.0.0.1")


class AnswerIpTest(_Base):
    def test_answer_continuation_records_ip(self):
        c = self._client()
        h = {"Authorization": "Bearer " + self.MAIN}
        c.post("/api/rules/pick/try", headers=h)
        claimed = self.kernel.claim_job()
        self.assertIsNotNone(claimed)
        from autoloop.protocol import Receipt
        self.kernel.submit_receipt(Receipt(
            job_id=claimed.id, ok=True, reply="做完了", output="做完了",
            ask=[{"title": "继续吗", "text": "还有两处", "options": ["继续", "停"]}]))
        card = next(x for x in self.kernel.cards.values() if x.status == "open")
        r = c.post("/api/answer", json={"card_id": card.id, "answer": "0"}, headers=h)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        new_id = r.get_json()["job_id"]
        detail = c.get("/api/jobs/" + new_id, headers=h).get_json()["job"]
        self.assertEqual(detail["via_ip"], "127.0.0.1")
        self.assertEqual(detail["via_by"], "管理员")
        self.assertEqual(detail["origin"], "answer")


class ResponseFileTest(_Base):
    def test_full_response_is_saved_and_downloadable(self):
        from autoloop import agent
        c = self._client()
        h = {"Authorization": "Bearer " + self.MAIN}
        r = c.post("/api/rules/pick/try", headers=h)
        self.assertEqual(r.status_code, 200)
        job_id = c.get("/api/jobs", headers=h).get_json()["jobs"][0]["id"]
        body = "第一行\n" + ("x" * 30000) + "\n最后一行"
        path = agent.save_response(job_id, body)
        self.assertTrue(path)
        self.assertEqual(Path(path).read_text(encoding="utf-8"), body,
                         "落盘必须是全文，不能截断")
        detail = c.get("/api/jobs/" + job_id, headers=h).get_json()
        self.assertTrue(detail["job"]["response_file"].endswith(job_id + ".txt"))
        got = c.get("/api/jobs/" + job_id + "/response.txt", headers=h)
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got.get_data(as_text=True), body)

    def test_response_file_missing_404(self):
        c = self._client()
        h = {"Authorization": "Bearer " + self.MAIN}
        c.post("/api/rules/pick/try", headers=h)
        job_id = c.get("/api/jobs", headers=h).get_json()["jobs"][0]["id"]
        self.assertEqual(c.get("/api/jobs/" + job_id + "/response.txt",
                               headers=h).status_code, 404)

    def test_response_file_admin_only(self):
        from autoloop.security import admin_only
        self.assertTrue(admin_only("GET", "/api/jobs/job_x/response.txt"),
                        "原始响应可能含内部信息，访客不该能下载")


if __name__ == "__main__":
    unittest.main()
