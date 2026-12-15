"""webapp.py 的错误分支批测：把每条路由用「坏输入」打一遍。

正常路径已经由 test_webapp_routes.py 覆盖，这里专门打 400/404 分支：
缺字段、类型不对、路径参数不存在、请求体不是 JSON、Content-Type 缺失。
判定只有一条：**不许 500**（真出 500 说明服务端没接住坏输入）。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path


def _write(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class WebappErrorBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.work = self.tmp / "work"
        self.work.mkdir()
        (self.work / "note.txt").write_text("hello\n", encoding="utf-8")
        _write(self.home / "rules.json", {"rules": [
            {"name": "日报", "when": {"cron": "0 9 * * *"}, "to": "agent",
             "prompt": "写日报", "visibility": "public"},
        ]})
        _write(self.home / "config.json", {
            "agents": {"fake": {"use": "icode",
                                "binary": [sys.executable, "-c", "print(1)"],
                                "timeout": 30}},
            "channels": {}, "notify": [],
            "hub": {"host": "127.0.0.1", "port": 4188},
        })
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
        self.source = HttpSource(self.kernel, self.config, {})
        self.app = create_app(self.source)
        self.app.config["TESTING"] = True
        self.app.config["GOAL_V3_HOME"] = str(self.tmp / "goals")
        self.client = self.app.test_client()

    def tearDown(self):
        try:
            self.kernel.stop()          # type: ignore[attr-defined]
        except Exception:
            pass
        if self.old_home is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self.old_home

    # ---- 工具 ----
    def rules(self):
        out = []
        for rule in self.app.url_map.iter_rules():
            if rule.endpoint == "static":
                continue
            path = rule.rule
            for arg in rule.arguments:
                path = path.replace(f"<{arg}>", "nope")
                path = path.replace(f"<path:{arg}>", "nope")
                path = path.replace(f"<int:{arg}>", "0")
            out.append((sorted(rule.methods - {"HEAD", "OPTIONS"}), path, rule.endpoint))
        return out


class RouteSweepTest(WebappErrorBase):
    def test_every_route_survives_bad_input(self):
        bad = []
        for methods, path, endpoint in self.rules():
            for method in methods:
                cases = []
                if method in ("POST", "PUT", "PATCH"):
                    cases = [
                        ("empty-json", {"json": {}}),
                        ("no-body", {}),
                        ("garbage-json", {"data": "{这不是 JSON",
                                          "content_type": "application/json"}),
                        ("wrong-types", {"json": {"id": 1, "goal": [], "value": "x",
                                                  "name": 3, "checkpoints": "abc",
                                                  "pythonVenv": 42, "checkTimeout": "abc"}}),
                    ]
                elif method == "DELETE":
                    cases = [("no-body", {})]
                else:
                    cases = [
                        ("bad-query", {"query_string": {"limit": "abc", "page": "-1",
                                                        "days": "x", "tab": "nope"}}),
                    ]
                for label, kwargs in cases:
                    try:
                        resp = self.client.open(path, method=method, **kwargs)
                    except Exception as e:                      # 抛异常也算没接住
                        bad.append(f"{method} {path} [{label}] 抛异常 {e!r}")
                        continue
                    if resp.status_code >= 500:
                        body = (resp.get_data(as_text=True) or "")[:160]
                        bad.append(f"{method} {path} [{label}] -> {resp.status_code} {body}")
        self.assertEqual(bad, [], "以下路由没接住坏输入：\n" + "\n".join(bad))


class ConfigValidationTest(WebappErrorBase):
    def _post(self, body):
        return self.client.post("/api/config", json=body)

    def test_config_type_and_range_errors(self):
        base = {"maxConcurrent": 2, "retentionDays": 30, "agentTimeout": 600,
                "negativeOptions": [], "backupKeep": 5, "logLevel": "info",
                "requireAuth": False, "systemPrompt": "", "promptTemplates": {},
                "pythonVenv": "", "checkTimeout": 300}
        cases = [
            {"maxConcurrent": "很多"},
            {"maxConcurrent": 0},
            {"retentionDays": -1},
            {"agentTimeout": 1},
            {"checkTimeout": 0},
            {"checkTimeout": 999999},
            {"logLevel": "不存在"},
            {"requireAuth": "是"},
            {"pythonVenv": 123},
            {"pythonVenv": "/不存在/的/路径"},
            {"negativeOptions": "不是数组"},
            {"promptTemplates": []},
        ]
        for patch in cases:
            body = dict(base)
            body.update(patch)
            resp = self._post(body)
            self.assertLess(resp.status_code, 500, f"{patch} 返回 {resp.status_code}")
            data = resp.get_json() or {}
            if resp.status_code == 200 and patch.get("pythonVenv") == "/不存在/的/路径":
                self.assertIn("pythonVenv", json.dumps(data, ensure_ascii=False))

    def test_config_get_query_flags(self):
        for qs in ("", "?probe=1", "?probe=venv", "?fields=pythonVenv"):
            resp = self.client.get("/api/config" + qs)
            self.assertEqual(resp.status_code, 200, qs)


class GoalErrorPathTest(WebappErrorBase):
    """目标接口的 404 / 400 分支。"""

    def test_unknown_goal(self):
        for path in ("/v3/api/goals/nope", "/v3/api/goals/nope/run",
                     "/v3/api/goals/nope/verify", "/v3/api/goals/nope/approve",
                     "/v3/api/goals/nope/reject", "/v3/api/goals/nope/okr"):
            resp = self.client.get(path) if path.endswith(("nope", "okr")) \
                else self.client.post(path, json={})
            self.assertIn(resp.status_code, (400, 404, 405), path)

    def test_put_broken_definition(self):
        payloads = [
            {},
            {"title": ""},
            {"title": "x", "objective": {"statement": ""}},
            {"title": "x", "checkpoints": [{"name": ""}]},
            {"title": "x", "checkpoints": [{"name": "c", "type": "瞎写的"}]},
            {"goal": []},
            {"kr": [{"id": None}]},
        ]
        for payload in payloads:
            resp = self.client.put("/v3/api/goals/nope", json=payload)
            self.assertLess(resp.status_code, 500, f"{payload} -> {resp.status_code}")

    def test_acceptance_test_errors(self):
        for body in ({}, {"cwd": "/不存在"}, {"cwd": ".", "type": "cmd"},
                     {"cwd": ".", "type": "cmd", "cmd": ""},
                     {"cwd": ".", "type": "unknown"}):
            resp = self.client.post("/v3/api/acceptance/test", json=body)
            self.assertLess(resp.status_code, 500, f"{body} -> {resp.status_code}")

    def test_rule_errors(self):
        for body in ({}, {"name": ""}, {"name": "x", "when": "明天"},
                     {"name": "x", "when": {"cron": "不是 cron"}},
                     {"name": "x", "prompt": 1},
                     {"name": "不存在"}):
            resp = self.client.post("/api/rules", json=body)
            self.assertLess(resp.status_code, 500, f"{body} -> {resp.status_code}")
        for body in ({}, {"name": ""}, {"name": "不存在"}):
            resp = self.client.put("/api/rules/nope", json=body)
            self.assertLess(resp.status_code, 500, f"{body} -> {resp.status_code}")
        self.assertIn(self.client.delete("/api/rules/nope").status_code,
                      (200, 400, 404))
        self.assertLess(self.client.post("/api/rules/order", json={}).status_code, 500)
        self.assertLess(self.client.post("/api/rules/order",
                                         json={"order": [1, 2]}).status_code, 500)
        self.assertLess(self.client.post("/api/rules/pin",
                                         json={"name": "不存在"}).status_code, 500)


if __name__ == "__main__":
    unittest.main()
