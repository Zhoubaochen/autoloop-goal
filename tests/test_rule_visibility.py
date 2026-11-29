"""规则查看范围：private 仅管理员；public 临时口令可见。

覆盖用户诉求：
  1. 规则列表/详情按 visibility 过滤，私有规则对临时口令连名字都不返回；
  2. 执行记录（列表、详情、导出、拍板记录、仪表盘）按同一权限过滤；
  3. 公开规则详情不把本机目录、技能路径带给临时口令。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from autoloop import tokens
from autoloop.authkey import hash_token


class RuleVisibilityTest(unittest.TestCase):
    MAIN = "main-token-32-chars-abcdefghijkl"
    GUEST = "guest-token-32-chars-abcdefghij"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.home = Path(self.tmp.name)
        self._old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        (self.home / "config.json").write_text(json.dumps({
            "agents": {"fake": {"use": "command",
                                "command": ["python3", "-c", "print('ok')"]}},
            "hub": {"host": "127.0.0.1", "port": 4329},
            "channels": {"desktop": {"use": "desktop"}}, "notify": [],
        }), encoding="utf-8")
        (self.home / "rules.json").write_text(json.dumps({"rules": [
            {"name": "pub-rule", "visibility": "public",
             "when": {"cron": "0 9 * * *", "manual": True},
             "prompt": "公开规则提示词", "agent": "fake",
             "cwd": "/home/secret-project", "skill": "skills/private.md"},
            {"name": "pri-rule", "visibility": "private",
             "when": {"sources": ["http"], "types": ["ui.test"]},
             "prompt": "私有规则提示词", "agent": "fake"},
        ]}), encoding="utf-8")

    def tearDown(self):
        if self._old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old
        kernel = getattr(self, "kernel", None)
        if kernel is not None:
            try:
                kernel.store.close()
            except Exception:
                pass
        self.tmp.cleanup()

    def _client(self):
        try:
            from flask import Flask  # noqa: F401
        except ImportError:
            self.skipTest("没装 flask")
        from autoloop.config import Config
        from autoloop.kernel import Job, Kernel
        from autoloop.store import Store
        from autoloop.webapp import create_app

        cfg = Config.load(self.home / "config.json")
        cfg.require_auth = True
        kernel = Kernel(cfg, Store(self.home / "autoloop.db"))
        kernel.reload_rules()
        # 造两条不同规则的任务，验证执行记录过滤
        kernel.jobs["job_pub"] = Job(
            id="job_pub", rule="pub-rule", agent="fake", cwd="/home/secret-project",
            prompt="公开任务", event_id="ev_pub", etype="cron.day", object="o",
            hop=0, status="done", output="public output", reply="公开结果",
            data={"chat_session": "sess_secret", "dingtalk_route": "IM_GROUP"},
            via_ip="10.1.2.3", watch="/home/secret-project/watch")
        kernel.jobs["job_pri"] = Job(
            id="job_pri", rule="pri-rule", agent="fake", cwd="/home/secret-project",
            prompt="私有任务", event_id="ev_pri", etype="ui.test", object="o",
            hop=0, status="done", output="private output", reply="私有结果")
        # 拍板记录：只断言规则级过滤
        kernel.answer_records = lambda: [
            {"rule": "pub-rule", "job_id": "job_pub", "answer": "公开回答",
             "answered_by": "甲", "answered_at": "2026-11-15 10:00:00"},
            {"rule": "pri-rule", "job_id": "job_pri", "answer": "私有回答",
             "answered_by": "乙", "answered_at": "2026-11-15 10:00:00"},
        ]
        tokens.create(self.home, "访客", 1)  # 只用于生成临时口令表
        token_store = json.loads((self.home / "tokens.json").read_text("utf-8"))
        token_store["tokens"][0]["tokenHash"] = hash_token(self.GUEST)
        token_store["tokens"][0]["tokenHint"] = self.GUEST[:8]
        (self.home / "tokens.json").write_text(json.dumps(token_store), encoding="utf-8")
        self.kernel = kernel
        main = self.MAIN

        class Src:
            def __init__(self):
                self.kernel = kernel
                self.config = cfg
                self.host = "127.0.0.1"
                self.port = 4329
                self.source_key = ""
                self.owner_key = ""
                self.access_token_hash = hash_token(main)
                self.cli_key = ""

        return create_app(Src()).test_client()

    def _headers(self, token):
        return {"Authorization": "Bearer " + token}

    def test_rules_list_filters_private_for_guest(self):
        c = self._client()
        admin = c.get("/api/rules", headers=self._headers(self.MAIN))
        self.assertEqual(admin.status_code, 200, admin.get_data(as_text=True))
        self.assertEqual({r["name"] for r in admin.get_json()["rules"]},
                         {"pub-rule", "pri-rule"})

        guest = c.get("/api/rules", headers=self._headers(self.GUEST))
        self.assertEqual(guest.status_code, 200, guest.get_data(as_text=True))
        rules = guest.get_json()["rules"]
        self.assertEqual([r["name"] for r in rules], ["pub-rule"])
        self.assertEqual(rules[0]["visibility"], "public")
        # 公开规则也不把本机目录/技能路径带出去
        self.assertNotIn("cwd", rules[0])
        self.assertNotIn("skill", rules[0])

    def test_rule_detail_private_is_404_for_guest(self):
        c = self._client()
        ok = c.get("/api/rules/pub-rule", headers=self._headers(self.GUEST))
        self.assertEqual(ok.status_code, 200, ok.get_data(as_text=True))
        self.assertEqual(ok.get_json()["rule"]["prompt"], "公开规则提示词")
        denied = c.get("/api/rules/pri-rule", headers=self._headers(self.GUEST))
        self.assertEqual(denied.status_code, 404, denied.get_data(as_text=True))
        admin = c.get("/api/rules/pri-rule", headers=self._headers(self.MAIN))
        self.assertEqual(admin.status_code, 200, admin.get_data(as_text=True))

    def test_jobs_list_and_detail_follow_visibility(self):
        c = self._client()
        admin = c.get("/api/jobs", headers=self._headers(self.MAIN)).get_json()
        self.assertEqual(admin["total"], 2)
        guest = c.get("/api/jobs", headers=self._headers(self.GUEST)).get_json()
        self.assertEqual([j["id"] for j in guest["jobs"]], ["job_pub"])
        self.assertEqual(guest["total"], 1)
        self.assertEqual(guest["counts"]["done"], 1)
        ok = c.get("/api/jobs/job_pub", headers=self._headers(self.GUEST))
        self.assertEqual(ok.status_code, 200, ok.get_data(as_text=True))
        detail = ok.get_json()["job"]
        self.assertEqual(detail["cwd"], "")
        self.assertNotIn("sess_secret", json.dumps(ok.get_json(), ensure_ascii=False))
        self.assertEqual(detail["via_ip"], "")
        self.assertEqual(detail["watch"], "")
        self.assertEqual(detail["data"], {})
        self.assertEqual(detail["response_file"], "")
        export = c.get("/api/jobs/job_pub/export.md", headers=self._headers(self.GUEST))
        self.assertEqual(export.status_code, 200, export.get_data(as_text=True))
        self.assertNotIn("10.1.2.3", export.get_data(as_text=True))
        denied = c.get("/api/jobs/job_pri", headers=self._headers(self.GUEST))
        self.assertEqual(denied.status_code, 404)
        denied_export = c.get("/api/jobs/job_pri/export.md", headers=self._headers(self.GUEST))
        self.assertEqual(denied_export.status_code, 404)

    def test_create_defaults_private_and_update_keeps_public(self):
        c = self._client()
        # 新建规则不写 visibility 时默认私有，避免脚本/CLI 建规则时意外公开
        created = c.post("/api/rules", headers=self._headers(self.MAIN), json={
            "name": "created-private",
            "when": {"manual": True},
            "prompt": "新建默认私有",
        }).get_json()
        self.assertEqual(created["rule"]["visibility"], "private")
        # 编辑公开规则时不带 visibility，不能把公开收回私有
        updated = c.put("/api/rules/pub-rule", headers=self._headers(self.MAIN), json={
            "name": "pub-rule",
            "when": {"manual": True},
            "prompt": "只改提示词",
        }).get_json()
        self.assertEqual(updated["rule"]["visibility"], "public")
        self.assertEqual(updated["rule"]["prompt"], "只改提示词")

    def test_answers_and_dashboard_follow_visibility(self):
        c = self._client()
        # 「拍板记录」沿用原安全模型：临时口令没有这个 Tab，接口也仍是主口令专属；
        # 这里只验证管理员能看到全部，公开规则不会让临时口令多拿一个入口。
        guest_answers = c.get("/api/answers", headers=self._headers(self.GUEST))
        self.assertEqual(guest_answers.status_code, 403)
        admin_answers = c.get("/api/answers", headers=self._headers(self.MAIN)).get_json()
        self.assertEqual(admin_answers["total"], 2)

        guest_dash = c.get("/api/dashboard", headers=self._headers(self.GUEST)).get_json()
        self.assertEqual(guest_dash["summary"]["total"], 1)
        self.assertEqual([r["rule"] for r in guest_dash["byRule"]], ["pub-rule"])
        admin_dash = c.get("/api/dashboard", headers=self._headers(self.MAIN)).get_json()
        self.assertEqual(admin_dash["summary"]["total"], 2)

    def test_state_hides_private_rule_names(self):
        c = self._client()
        guest = c.get("/api/state", headers=self._headers(self.GUEST)).get_json()
        self.assertEqual(guest["status"]["rules"], ["pub-rule"])
        self.assertEqual(guest["status"]["jobs"], 1)
        admin = c.get("/api/state", headers=self._headers(self.MAIN)).get_json()
        self.assertEqual(set(admin["status"]["rules"]), {"pub-rule", "pri-rule"})

    def test_guest_cannot_export_all_rules(self):
        c = self._client()
        r = c.get("/api/rules/export", headers=self._headers(self.GUEST))
        self.assertEqual(r.status_code, 403, r.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
