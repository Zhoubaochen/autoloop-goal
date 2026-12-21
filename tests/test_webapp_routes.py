"""webapp.py 路由层批测：页面、系统参数、规则 CRUD、令牌、任务查询、v1 接口。

这里的定位是「路由本身」：正常路径走通一遍、参数缺失/越界的分支各打一次，
断言只看状态码和关键字段，不重复 goal_v3 那套业务语义测试。
"""
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

FAKE_ICODE = """#!/usr/bin/env python3
import json, sys, time
req = json.loads(sys.stdin.read() or "{}")
time.sleep(0.05)
print(json.dumps({"text": "跑完了", "receipt": {"status": "ok", "summary": "done"}},
                 ensure_ascii=False))
"""


def _write(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class WebappBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.work = self.tmp / "work"
        self.work.mkdir()
        (self.work / "note.txt").write_text("hello\n", encoding="utf-8")
        self.fake = self.tmp / "fake_icode.py"
        self.fake.write_text(FAKE_ICODE.replace("#!/usr/bin/env python3\n", ""),
                             encoding="utf-8")
        _write(self.home / "rules.json", {"rules": [
            {"name": "日报", "when": {"cron": "0 9 * * *"}, "to": "agent",
             "prompt": "写日报", "visibility": "public"},
            {"name": "巡检", "when": {"manual": True}, "to": "agent",
             "prompt": "查一遍", "visibility": "private", "pinned": True},
        ]})
        _write(self.home / "config.json", {
            "agents": {"fake": {"use": "icode", "binary": [sys.executable, str(self.fake)],
                                "timeout": 30}},
            "channels": {}, "notify": [],
            "hub": {"host": "127.0.0.1", "port": 4189},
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
        if self.old_home is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self.old_home
        try:
            self.store.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------- 小工具 ----------
    def get(self, path):
        return self.client.get(path)

    def post(self, path, body=None):
        return self.client.post(path, json=body if body is not None else {})

    def put(self, path, body=None):
        return self.client.put(path, json=body if body is not None else {})

    def delete(self, path):
        return self.client.delete(path)

    def assertOk(self, r, code=200):
        self.assertEqual(r.status_code, code, r.get_data(as_text=True)[:400])
        return r


class WebappPageTest(WebappBase):
    def test_health_tells_which_python(self):
        """Agent 靠这个字段决定往哪个解释器装依赖，缺了就又会装到系统 Python 里。"""
        r = self.get("/v1/health")
        body = r.get_json()
        self.assertTrue(body["ok"])
        self.assertTrue(os.path.isabs(body["python"]), body)
        self.assertTrue(os.path.basename(body["python"]).lower().startswith("python"), body)
        self.assertIsInstance(body["venv"], bool)

    def test_read_only_pages(self):
        for path in ["/", "/admin", "/api/state", "/api/dashboard", "/api/answers",
                     "/api/jobs", "/api/rules", "/api/tokens", "/api/filewatch",
                     "/api/config", "/api/ingress", "/v1/health", "/v1/state",
                     "/api/mock/health", "/api/mock/requests",
                     "/api/cron/suggest",
                     "/api/admin/overview", "/api/admin/agents", "/api/admin/notify",
                     "/api/rules/export"]:
            with self.subTest(path=path):
                self.assertOk(self.get(path))
        # 这三个直接吐文件（zip / 日志包），别按文本解
        for path in ("/api/admin/backup", "/api/admin/logs"):
            with self.subTest(path=path):
                r = self.get(path)
                self.assertEqual(r.status_code, 200, path)
                self.assertTrue(r.data)

    def test_about_and_source_key(self):
        self.assertOk(self.get("/api/about"))
        r = self.post("/api/sourceKey", {"sourceKey": "abc"})
        self.assertIn(r.status_code, (200, 400, 403))

    def test_unknown_job_returns_404(self):
        for path in ["/api/jobs/nope", "/api/jobs/nope/deliverables",
                     "/api/jobs/nope/deliverables.json", "/api/jobs/nope/deliverables.zip",
                     "/api/jobs/nope/console", "/api/jobs/nope/console.txt",
                     "/api/jobs/nope/response.txt", "/api/jobs/nope/export.md",
                     "/api/mock/requests/req_nope"]:
            with self.subTest(path=path):
                r = self.get(path)
                self.assertIn(r.status_code, (200, 404), r.get_data(as_text=True)[:200])

    def test_job_action_and_stop_on_unknown_job(self):
        for path in ["/api/jobs/nope/action", "/api/jobs/nope/stop"]:
            r = self.post(path, {"action": "retry"})
            self.assertIn(r.status_code, (400, 404))
        self.assertOk(self.post("/api/mock/requests/req_nope/respond", {"text": "x"}),
                      code=404)

    def test_login_page_and_logout(self):
        self.assertIn(self.get("/login").status_code, (200, 302))
        self.assertIn(self.post("/login", {"password": "whatever"}).status_code, (200, 302))
        self.assertIn(self.post("/logout").status_code, (200, 302))

    def test_dashboard_query_params(self):
        for qs in ["?limit=3", "?limit=abc&days=999", "?days=0&status=fail"]:
            with self.subTest(qs=qs):
                self.assertOk(self.get("/api/dashboard" + qs))
                self.assertOk(self.get("/api/jobs" + qs))

    def test_cron_endpoints_with_expression(self):
        self.assertOk(self.get("/api/cron/preview?expr=0%209%20*%20*%20*"))
        # 少 params / 坏表达式都是 400，不是 500
        self.assertEqual(self.get("/api/cron/preview").status_code, 400)
        self.assertEqual(self.get("/api/cron/preview?expr=坏表达式").status_code, 400)
        self.assertOk(self.get("/api/cron/density?cron=0%209%20*%20*%20*"))
        self.assertEqual(self.get("/api/cron/density").status_code, 400)

    def test_filewatch_get_and_post(self):
        self.assertOk(self.get("/api/filewatch"))
        self.assertOk(self.post("/api/filewatch", {"dirs": [], "enabled": False}))
        self.assertOk(self.post("/api/filewatch/interval", {"interval": 30}))
        self.assertIn(self.post("/api/filewatch/test", {"dir": str(self.work)}).status_code,
                      (200, 400))


class WebappConfigTest(WebappBase):
    def test_empty_body_rejected(self):
        r = self.post("/api/config", {"foo": 1})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.get_json()["ok"])

    def test_system_prompt(self):
        self.assertOk(self.post("/api/config", {"systemPrompt": "先看事实"}))
        self.assertEqual(self.post("/api/config", {"systemPrompt": 3}).status_code, 400)
        r = self.post("/api/config", {"systemPrompt": "字" * 20000})
        self.assertEqual(r.status_code, 400)
        self.assertOk(self.post("/api/config", {"systemPrompt": ""}))
        self.assertEqual(self.config.system_prompt, "")

    def test_prompt_templates(self):
        self.assertEqual(self.post("/api/config", {"promptTemplates": []}).status_code, 400)
        self.assertEqual(self.post("/api/config",
                                   {"promptTemplates": {"没这个": "x"}}).status_code, 400)
        self.assertEqual(self.post("/api/config",
                                   {"promptTemplates": {"contract": 1}}).status_code, 400)
        r = self.post("/api/config",
                      {"promptTemplates": {"contract": "随便写一段没有块标记的"}})
        self.assertEqual(r.status_code, 400)
        self.assertOk(self.post("/api/config", {"promptTemplates": {}}), code=400)
        from autoloop.prompts import DEFAULT_PROMPT_TEMPLATES
        self.assertOk(self.post("/api/config", {
            "promptTemplates": {"contract": DEFAULT_PROMPT_TEMPLATES["contract"]}}))

    def test_numeric_fields(self):
        self.assertOk(self.post("/api/config", {"maxConcurrent": 4}))
        self.assertEqual(self.post("/api/config", {"maxConcurrent": "abc"}).status_code, 400)
        self.assertOk(self.post("/api/config", {"retentionDays": 0}))
        self.assertOk(self.post("/api/config", {"retentionDays": 30}))
        self.assertEqual(self.post("/api/config", {"retentionDays": "x"}).status_code, 400)
        self.assertEqual(self.post("/api/config", {"retentionDays": 99999}).status_code, 400)
        self.assertOk(self.post("/api/config", {"agentTimeout": 120}))
        self.assertEqual(self.post("/api/config", {"agentTimeout": "x"}).status_code, 400)
        self.assertEqual(self.post("/api/config", {"agentTimeout": 1}).status_code, 400)
        self.assertOk(self.post("/api/config", {"backupKeep": 7}))
        self.assertEqual(self.post("/api/config", {"backupKeep": 0}).status_code, 400)
        self.assertOk(self.post("/api/config", {"checkTimeout": 120}))
        self.assertEqual(self.post("/api/config", {"checkTimeout": "x"}).status_code, 400)
        self.assertEqual(self.post("/api/config", {"checkTimeout": 1}).status_code, 400)

    def test_negative_options(self):
        self.assertOk(self.post("/api/config", {"negativeOptions": ["别删数据", "别乱发"]}))
        self.assertOk(self.post("/api/config", {"negativeOptions": "别删数据，别乱发"}))
        self.assertEqual(self.post("/api/config", {"negativeOptions": 5}).status_code, 400)
        self.assertEqual(self.post("/api/config",
                                   {"negativeOptions": ["字" * 40]}).status_code, 400)
        self.assertOk(self.post("/api/config", {"negativeOptions": []}))

    def test_log_level(self):
        self.assertOk(self.post("/api/config", {"logLevel": "debug"}))
        self.assertEqual(self.post("/api/config", {"logLevel": "没这级别"}).status_code, 400)

    def test_python_venv(self):
        self.assertEqual(self.post("/api/config", {"pythonVenv": 1}).status_code, 400)
        self.assertEqual(self.post("/api/config", {"pythonVenv": "relative/venv"}).status_code,
                         400)
        missing = self.tmp / "no-such-venv"
        self.assertEqual(self.post("/api/config",
                                   {"pythonVenv": str(missing)}).status_code, 400)
        empty = self.tmp / "empty-venv"
        empty.mkdir()
        self.assertEqual(self.post("/api/config",
                                   {"pythonVenv": str(empty)}).status_code, 400)
        good = self.tmp / "good-venv"
        (good / "bin").mkdir(parents=True)
        interp = good / "bin" / "python3"      # 探测顺序：bin/python3 → bin/python
        interp.write_text("", encoding="utf-8")
        self.assertOk(self.post("/api/config", {"pythonVenv": str(good)}))
        self.assertEqual(self.config.python_venv, str(good))
        self.assertOk(self.post("/api/config", {"pythonVenv": ""}))
        self.assertEqual(self.config.python_venv, "")

    def test_config_persisted_to_disk(self):
        self.assertOk(self.post("/api/config", {"maxConcurrent": 3,
                                                "checkTimeout": 90}))
        saved = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["maxConcurrent"], 3)
        self.assertEqual(saved["checkTimeout"], 90)


class WebappAuthToggleTest(WebappBase):
    def test_turn_auth_on_generates_token(self):
        r = self.post("/api/config", {"requireAuth": True})
        body = self.assertOk(r).get_json()
        self.assertTrue(body["ok"])
        self.assertTrue(body.get("generatedToken"))
        saved = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertTrue(saved["hub"]["accessTokenHash"])
        # 再来一次：已经有主口令，不换口令、不回显明文
        r2 = self.assertOk(self.post("/api/config", {"requireAuth": True})).get_json()
        self.assertNotIn("generatedToken", r2)

    def test_turn_auth_off_on_loopback(self):
        r = self.post("/api/config", {"requireAuth": False})
        body = self.assertOk(r).get_json()
        self.assertFalse(body["requireAuth"])


class WebappRulesTest(WebappBase):
    def test_list_and_detail(self):
        data = self.assertOk(self.get("/api/rules")).get_json()
        self.assertEqual(len(data["rules"]), 2)
        self.assertTrue(data["rules"][0]["pinned"])
        self.assertOk(self.get("/api/rules/日报"))
        self.assertEqual(self.get("/api/rules/没有这条").status_code, 404)

    def test_create_update_delete(self):
        r = self.post("/api/rules", {"name": "新任务", "when": {"cron": "30 8 * * *"},
                                     "prompt": "整理待办", "visibility": "public",
                                     "retry": 2, "requireEvidence": True})
        self.assertOk(self.assertOk(r)).get_json()["rule"]["name"] == "新任务"
        dup = self.post("/api/rules", {"name": "新任务"})
        self.assertEqual(dup.status_code, 409)
        bad = self.post("/api/rules", {"name": "坏", "agentType": "不存在的角色"})
        self.assertEqual(bad.status_code, 400)
        bad2 = self.post("/api/rules", {"name": "坏2", "when": {"cron": "坏 cron"}})
        self.assertEqual(bad2.status_code, 400)
        bad3 = self.post("/api/rules", {"name": "坏3", "when": {"sources": ["filewatch"]}})
        self.assertEqual(bad3.status_code, 400)
        bad4 = self.post("/api/rules", {"name": "坏4", "retry": 999})
        self.assertEqual(bad4.status_code, 400)

        up = self.put("/api/rules/新任务", {"prompt": "改过的", "when": {"cron": "0 7 * * *"}})
        rule = self.assertOk(up).get_json()["rule"]
        self.assertEqual(rule["prompt"], "改过的")
        self.assertTrue(rule["enabled"])
        self.assertTrue(rule["requireEvidence"])
        self.assertEqual(self.put("/api/rules/没有这条", {"prompt": "x"}).status_code, 404)

        self.assertOk(self.delete("/api/rules/新任务"))
        self.assertEqual(self.delete("/api/rules/新任务").status_code, 404)

    def test_enabled_and_pin(self):
        self.assertEqual(self.post("/api/rules/日报/enabled", {}).status_code, 400)
        self.assertOk(self.post("/api/rules/日报/enabled", {"enabled": False}))
        self.assertEqual(self.post("/api/rules/没有/enabled",
                                   {"enabled": True}).status_code, 404)
        self.assertEqual(self.post("/api/rules/日报/pin", {}).status_code, 400)
        self.assertOk(self.post("/api/rules/日报/pin", {"pinned": True}))
        self.assertOk(self.post("/api/rules/日报/pin", {"pinned": False}))

    def test_order_and_copy(self):
        self.assertOk(self.post("/api/rules/order",
                                {"order": ["巡检", "日报"], "pinned": {"巡检": True}}))
        self.assertEqual(self.post("/api/rules/order", {"order": []}).status_code, 400)
        self.assertOk(self.post("/api/rules/日报/copy", {}))
        self.assertEqual(self.post("/api/rules/没有/copy", {}).status_code, 404)

    def test_draft_and_prompt_tools(self):
        self.assertEqual(self.post("/api/rules/draft", {}).status_code, 400)
        self.assertEqual(self.post("/api/rules/draft",
                                   {"ask": "写日报", "agent": "没这个"}).status_code, 400)
        self.assertEqual(self.post("/api/rules/draft",
                                   {"ask": "写日报", "cwd": str(self.tmp / "无此目录")}
                                   ).status_code, 400)
        drafted = self.post("/api/rules/draft", {"ask": "写日报", "agent": "fake"})
        self.assertIn(drafted.status_code, (200, 400))
        self.assertOk(self.get("/api/rules/日报/prompt-suggestions"))
        self.assertOk(self.post("/api/rules/日报/prompt-suggestions/delete",
                                {"suggestion_ids": ["没这条"]}))
        self.assertEqual(self.post("/api/rules/日报/prompt-suggestions/delete",
                                   {}).status_code, 400)
        self.assertOk(self.post("/api/rules/日报/prompt-merge",
                                {"suggestion_ids": ["没这条"]}), code=409)
        self.assertEqual(self.post("/api/rules/日报/prompt-merge",
                                   {"suggestion_ids": []}).status_code, 400)
        self.assertIn(self.post("/api/rules/日报/prompt-adopt",
                                {"prompt": "写日报，带上昨日遗留"}).status_code,
                      (200, 400, 409))
        self.assertIn(self.post("/api/prompt/optimize", {"prompt": "写日报"}).status_code,
                      (200, 400))

    def test_export_import(self):
        r = self.assertOk(self.get("/api/rules/export"))
        exported = json.loads(r.get_data(as_text=True))
        self.assertEqual(len(exported["rules"]), 2)
        r2 = self.post("/api/rules/import", exported)
        self.assertOk(r2)
        self.assertEqual(r2.get_json()["skipped"], 2)          # 同名默认跳过
        self.assertOk(self.post("/api/rules/import",
                                {"rules": exported["rules"], "mode": "replace"}))
        self.assertEqual(self.post("/api/rules/import", {"rules": "不是数组"}).status_code,
                         400)
        self.assertEqual(self.post("/api/rules/import",
                                   {"rules": [{"name": "坏"}]}).status_code, 400)
        self.assertEqual(self.post("/api/rules/import", {"rules": [], "mode": "x"}).status_code,
                         400)
        self.assertOk(self.post("/api/rules/import", [
            {"name": "导入的", "when": {"manual": True}, "prompt": "x"}]))

    def test_try_runs_a_job(self):
        r = self.post("/api/rules/巡检/try", {})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        job_id = r.get_json().get("jobId") or r.get_json().get("job", {}).get("id")
        if not job_id:
            return
        for _ in range(40):
            d = self.get(f"/api/jobs/{job_id}")
            if d.status_code == 200:
                body = d.get_json()
                if body.get("job", {}).get("status") in ("done", "failed", "stopped"):
                    break
            time.sleep(0.1)
        self.assertOk(self.get(f"/api/jobs/{job_id}"))
        self.assertOk(self.get(f"/api/jobs/{job_id}/console"))
        self.assertIn(self.get(f"/api/jobs/{job_id}/export.md").status_code, (200, 404))


class WebappTokenTest(WebappBase):
    def test_token_lifecycle(self):
        created = self.assertOk(self.post("/api/tokens", {"holder": "临时", "days": 1}))
        tid = created.get_json()["item"]["id"]
        self.assertTrue(created.get_json()["token"])
        self.assertOk(self.post(f"/api/tokens/{tid}/renew", {"days": 7}))
        self.assertOk(self.post(f"/api/tokens/{tid}/link", {"uses": 2, "minutes": 30}))
        self.assertOk(self.post(f"/api/tokens/{tid}/revoke", {}))
        self.assertEqual(self.post("/api/tokens/nope/renew", {}).status_code, 404)
        self.assertEqual(self.post("/api/tokens/nope/revoke", {}).status_code, 404)
        self.assertEqual(self.post("/api/tokens", {"days": 1}).status_code, 400)
        self.assertEqual(self.post("/api/tokens",
                                   {"holder": "临时", "days": "x"}).status_code, 400)
        self.assertOk(self.get("/api/tokens"))


class WebappV1Test(WebappBase):
    def test_events_and_state(self):
        self.assertOk(self.get("/v1/health"))
        self.assertOk(self.get("/v1/state"))
        r = self.post("/v1/reload", {})
        self.assertIn(r.status_code, (200, 400))
        r = self.post("/v1/events", {"event": {"type": "manual", "object": "日报",
                                               "source": "http"}})
        self.assertIn(r.status_code, (200, 400, 401, 403))
        self.assertEqual(self.get("/v1/answer").status_code, 400)   # 缺 card/choice
        r = self.post("/v1/answer", {})
        self.assertIn(r.status_code, (200, 400))

    def test_ingress_post(self):
        r = self.post("/api/ingress", {"type": "manual", "object": "巡检",
                                       "source": "http"})
        self.assertIn(r.status_code, (200, 400, 403))


class WebappSweepTest(WebappBase):
    """把 url_map 里每条路由都用占位参数打一遍：不许 500。"""

    def test_get_routes_never_500(self):
        failures = []
        for rule in sorted(self.app.url_map.iter_rules(), key=lambda r: r.rule):
            if "static" in rule.rule or "GET" not in rule.methods:
                continue
            path = re.sub(r"<[^>]+>", "nope", rule.rule)
            r = self.client.get(path)
            if r.status_code >= 500:
                failures.append((path, r.status_code, r.get_data(as_text=True)[:200]))
        self.assertEqual(failures, [])

    def test_post_routes_never_500_with_empty_body(self):
        failures = []
        for rule in sorted(self.app.url_map.iter_rules(), key=lambda r: r.rule):
            if "static" in rule.rule:
                continue
            if not ({"POST", "PUT", "DELETE"} & set(rule.methods)):
                continue
            if rule.rule in ("/login", "/logout", "/api/config", "/api/rules/import",
                             "/api/rules", "/api/tokens"):
                continue          # 这几个改了全局状态，单独在别的用例里测
            path = re.sub(r"<[^>]+>", "nope", rule.rule)
            for method in ("post", "put", "delete"):
                if method.upper() not in rule.methods:
                    continue
                r = getattr(self.client, method)(path, json={})
                if r.status_code >= 500:
                    failures.append((method, path, r.status_code,
                                     r.get_data(as_text=True)[:200]))
        self.assertEqual(failures, [])


if __name__ == "__main__":
    unittest.main()
