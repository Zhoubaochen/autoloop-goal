"""mock-agent：同步挂起、请求列表、人工响应、流式回写，以及接进 autoloop 的 e2e。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from mock_agent import build_server  # noqa: E402


def _json_req(url: str, method: str = "GET", body: dict | None = None, timeout: float = 5):
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class MockAgentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.server = build_server("127.0.0.1", 0, chunk_size=12, delay_ms=20)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def wait_request(self, status="waiting", timeout=5):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            last = _json_req(self.base + "/api/requests")
            for item in last["requests"]:
                if item["status"] == status:
                    return item
            time.sleep(0.1)
        self.fail(f"没有等到状态 {status} 的请求：{last}")

    def test_cli_streams_after_respond_and_writes_session(self):
        env = dict(os.environ)
        env["MOCK_AGENT_URL"] = self.base
        env["CHRYS_SESSION_ROOT_DIR"] = str(self.tmp / "chrys")
        env["MOCK_SESSION_ID"] = "1645882432fb"
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "scripts" / "mock_icode.py"), "run",
             "把 p95 降到 120ms", "-a", "Code", "-C", str(self.tmp), "-q"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        item = self.wait_request()
        _json_req(self.base + f"/api/requests/{item['id']}/respond", "POST", {
            "text": "已完成：p95 从 180ms 降到 112ms。",
            "mutations": [{"path": "out.txt", "operation": "create", "source": "write_file"}],
        })
        out, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(out.strip(), "已完成：p95 从 180ms 降到 112ms。")
        done = _json_req(self.base + "/api/requests")
        self.assertEqual(done["requests"][0]["status"], "done")
        # 对齐 iCode 的会话路径：%APPDATA%\\chrys\\sessions\\1645882432fb\\session.json
        session_file = self.tmp / "chrys" / "sessions" / "1645882432fb" / "session.json"
        self.assertTrue(session_file.is_file(), session_file)
        data = json.loads(session_file.read_text(encoding="utf-8"))
        self.assertEqual(data["meta"]["session_id"], item["session_id"])
        self.assertEqual(len(data["state"]["chrys_mutations"]["turns"]), 1)

    def test_ui_page_lists_requests_and_has_respond_form(self):
        with urllib.request.urlopen(self.base + "/", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("text/html", resp.headers.get("Content-Type", ""))
            page = resp.read().decode("utf-8")
        self.assertIn("Mock Agent 请求台", page)
        self.assertIn("待处理", page)
        self.assertIn("响应文本", page)
        self.assertIn("/api/requests/", page)
        self.assertIn("/respond", page)

    def test_sync_run_blocks_until_respond(self):
        import http.client
        body = json.dumps({"prompt": "等待人工回复", "agent": "Code", "cwd": str(self.tmp)}).encode()
        result = {}

        def call():
            conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
            conn.request("POST", "/api/run", body=body,
                         headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            result["status"] = resp.status
            result["lines"] = [json.loads(x) for x in resp.read().decode().splitlines() if x]
            conn.close()

        t = threading.Thread(target=call, daemon=True)
        t.start()
        item = self.wait_request()
        time.sleep(0.3)
        self.assertTrue(t.is_alive(), "没有响应时 /api/run 应该挂起等待")
        _json_req(self.base + f"/api/requests/{item['id']}/respond", "POST",
                 {"text": "回复内容", "chunks": ["回", "复", "内容"]})
        t.join(timeout=5)
        self.assertEqual(result["status"], 200)
        kinds = [x["type"] for x in result["lines"]]
        self.assertEqual(kinds[0], "start")
        self.assertEqual(kinds[-1], "done")
        self.assertTrue(all(x["type"] == "delta" for x in result["lines"][1:-1]))


class MockAgentE2ETest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"; self.home.mkdir()
        self.work = self.tmp / "work"; self.work.mkdir()
        (self.work / "value.txt").write_text("p95=112ms\n", encoding="utf-8")
        self.chrys = self.tmp / "chrys"
        self.server = build_server("127.0.0.1", 0, chunk_size=14, delay_ms=15)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        (self.home / "rules.json").write_text(json.dumps({"rules": []}), encoding="utf-8")
        (self.home / "config.json").write_text(json.dumps({
            "agents": {"mock": {"use": "icode",
                                "binary": str(ROOT / "scripts" / "mock_icode.py"),
                                "timeout": 60}},
            "channels": {}, "notify": [],
            "hub": {"host": "127.0.0.1", "port": 4190},
        }), encoding="utf-8")
        self.old = {k: os.environ.get(k) for k in
                    ("AGENT_AUTOLOOP_HOME", "CHRYS_SESSION_ROOT_DIR", "MOCK_AGENT_URL",
                     "MOCK_SESSION_ID")}
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        os.environ["CHRYS_SESSION_ROOT_DIR"] = str(self.chrys)
        os.environ["MOCK_AGENT_URL"] = self.base
        os.environ["MOCK_SESSION_ID"] = "1645882432fb"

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
        self.app.config["GOAL_V3_HOME"] = str(self.tmp / "goals")
        self.client = self.app.test_client()

    def tearDown(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.store.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def wait_goal(self, gid, statuses, timeout=10):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            r = self.client.get(f"/v3/api/goals/{gid}")
            last = r.get_json()
            if last["goal"]["status"] in statuses:
                return last
            time.sleep(0.1)
        self.fail(f"等目标状态超时：{last and last['goal']['status']}")

    def wait_mock(self, status="waiting", timeout=10):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            last = _json_req(self.base + "/api/requests")
            for item in last["requests"]:
                if item["status"] == status:
                    return item
            time.sleep(0.1)
        self.fail(f"autoloop 没有把请求送到 mock：{last}")

    def test_mock_proxy_and_page_are_integrated(self):
        r = self.client.get("/api/mock/health")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertTrue(r.get_json()["ok"])
        r = self.client.get("/api/mock/requests")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        page = self.client.get("/").get_data(as_text=True)
        self.assertNotIn('data-panel="mock"', page)
        self.assertIn('id="panel-mock"', page)
        self.assertIn("mock.js", page)
        mock_js = self.client.get("/static/js/mock.js").get_data(as_text=True)
        for marker in ("请求内容", "响应内容", "mockMarkdown", "mockOpenViewer", "查看完整"):
            self.assertIn(marker, mock_js)

    def test_v3_e2e_with_mock_agent(self):
        body = {
            "id": "mock_e2e", "title": "mock e2e", "outcome": "验证 v3 闭环",
            "cwd": str(self.work), "checks": [
                {"id": "C1", "type": "file", "cmd": "test -f out.txt", "target": "存在"},
                {"id": "C2", "type": "metric", "cmd": "cat value.txt", "target": "< 120ms"},
            ],
        }
        r = self.client.post("/v3/api/goals", json=body)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.client.post("/v3/api/goals/mock_e2e/run", json={})
        item = self.wait_mock("waiting")
        self.assertIn("mock e2e", item["prompt"])
        # mock 的响应把文件写到工作目录；真实 Agent 也会留下这个变更。
        (self.work / "out.txt").write_text("ok\n", encoding="utf-8")
        r = self.client.post(f"/api/mock/requests/{item['id']}/respond", json={
            "text": "已完成：p95=112ms，报告写到 out.txt。",
            "mutations": [{"path": "out.txt", "operation": "create", "source": "write_file"}],
        })
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        p = self.wait_goal("mock_e2e", {"executed", "failed"})
        self.assertEqual(p["run"]["status"], "executed", p)
        self.assertEqual(p["run"]["session"], "1645882432fb")
        self.assertTrue((self.chrys / "sessions" / "1645882432fb" / "session.json").is_file())
        self.assertTrue(any(c["path"] == "out.txt" for c in p["run"]["changes"]))
        proc = p["run"]["process"]
        self.assertTrue(any(x["kind"] == "tool" and x["name"] == "write_file" for x in proc), proc)
        self.assertTrue(any(x["kind"] == "text" and "p95" in x["result"] for x in proc), proc)
        self.client.post("/v3/api/goals/mock_e2e/verify", json={})
        p = self.wait_goal("mock_e2e", {"awaiting_user", "not_met"})
        self.assertEqual(p["goal"]["status"], "awaiting_user")
        self.assertEqual([c["status"] for c in p["run"]["verify"]["checks"]],
                         ["pass", "pass"])
        r = self.client.post("/v3/api/goals/mock_e2e/approve", json={})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()["goal"]["status"], "archived")


if __name__ == "__main__":
    unittest.main()
