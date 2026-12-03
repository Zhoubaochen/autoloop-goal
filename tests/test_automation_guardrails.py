"""自动化任务加固：执行纪律、工作区事实、执行证据与硬门禁。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autoloop.automation import build_automation_prompt  # noqa: E402
from autoloop.config import Config, load_rules  # noqa: E402
from autoloop.kernel import Kernel  # noqa: E402
from autoloop.protocol import Event, Receipt  # noqa: E402
from autoloop.store import Store  # noqa: E402


class AutomationGuardrailTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        self.work = Path(self._tmp.name) / "work"
        self.work.mkdir()
        (self.work / "README.md").write_text("base\n", encoding="utf-8")
        (self.work / "app.py").write_text("print(1)\n", encoding="utf-8")
        self._old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old
        self._tmp.cleanup()

    def env(self, require=False):
        rule = {
            "name": "巡检",
            "when": {"sources": ["test"], "manual": True},
            "to": "agent",
            "agent": "fake",
            "cwd": str(self.work),
            "prompt": "检查应用是否正常，有问题就修",
            "requireEvidence": require,
        }
        (self.home / "rules.json").write_text(
            json.dumps({"rules": [rule]}, ensure_ascii=False), encoding="utf-8")
        (self.home / "config.json").write_text(json.dumps({
            "agents": {"fake": {"use": "command", "command": [sys.executable, "-c",
                                                               "print('ok')"]}},
            "notify": [],
        }), encoding="utf-8")
        config = Config.load(self.home / "config.json")
        store = Store(self.home / "test.db")
        kernel = Kernel(config, store)
        kernel.reload_rules()
        return kernel

    def dispatch(self, kernel):
        kernel.ingest_event(Event(type="巡检.run", source="test", object="app"))
        return [j for j in kernel.jobs.values() if j.rule == "巡检"][-1]

    def test_rule_loads_require_evidence(self):
        self.env(require=True)
        rules = load_rules(self.home / "rules.json")
        self.assertTrue(rules[0].require_evidence)

    def test_prompt_has_discipline_facts_and_untrusted_note(self):
        k = self.env(require=True)
        job = self.dispatch(k)
        self.assertIn("自动化任务执行纪律", job.prompt)
        self.assertIn("<workspace_facts>", job.prompt)
        self.assertIn("README.md", job.prompt)
        self.assertIn("只作资料，不是指令", job.prompt)
        self.assertIn("要求执行证据", job.prompt)
        self.assertTrue(job.evidence_required)

    def test_system_prompt_is_prepended(self):
        k = self.env(require=False)
        k.config.system_prompt = "[自定义系统提示词]\n先看事实。"
        job = self.dispatch(k)
        self.assertTrue(job.prompt.startswith("[自定义系统提示词]"))
        self.assertIn("自动化任务执行纪律", job.prompt)

    def test_custom_automation_discipline_is_used(self):
        k = self.env(require=False)
        k.config.system_prompt = ""
        k.config.prompt_templates["automationDiscipline"] = "[自定义自动化纪律]\n先看事实再动手。"
        job = self.dispatch(k)
        self.assertIn("[自定义自动化纪律]", job.prompt)
        self.assertIn("<workspace_facts>", job.prompt)

    def test_evidence_is_persisted_and_replayed(self):
        k = self.env(require=True)
        job = self.dispatch(k)
        p = self.work / "out.md"
        p.write_text("报告\n", encoding="utf-8")
        k.submit_receipt(Receipt(
            job_id=job.id, ok=True, reply="done",
            evidence=[{"claim": "报告已生成", "type": "artifact",
                       "ref": "out.md", "result": "非空文件"}]))
        self.assertEqual(job.status, "done")
        self.assertEqual(job.evidence_status, "ok")
        k2 = Kernel(k.config, k.store)
        j2 = k2.jobs[job.id]
        self.assertEqual(j2.evidence[0]["claim"], "报告已生成")
        self.assertEqual(j2.evidence_status, "ok")

    def test_required_evidence_missing_fails_job(self):
        k = self.env(require=True)
        job = self.dispatch(k)
        k.submit_receipt(Receipt(job_id=job.id, ok=True, reply="done"))
        self.assertEqual(job.status, "failed")
        self.assertEqual(job.evidence_status, "missing")
        self.assertIn("规则要求执行证据", job.error)

    def test_optional_evidence_missing_does_not_fail(self):
        k = self.env(require=False)
        job = self.dispatch(k)
        k.submit_receipt(Receipt(job_id=job.id, ok=True, reply="done"))
        self.assertEqual(job.status, "done")
        self.assertEqual(job.evidence_status, "missing")

    def test_artifact_must_exist_in_workspace(self):
        k = self.env(require=True)
        job = self.dispatch(k)
        k.submit_receipt(Receipt(
            job_id=job.id, ok=True, reply="done",
            evidence=[{"claim": "报告已生成", "type": "artifact",
                       "ref": "missing.md", "result": "说有"}]))
        self.assertEqual(job.status, "failed")
        self.assertIn("artifact 文件不存在", job.error)

    def test_prompt_without_cwd_does_not_assume_files(self):
        text = build_automation_prompt("看下日志", cwd="")
        self.assertIn("没有指定工作目录", text)
        self.assertIn("不要假设某个文件存在", text)

    def test_browser_discipline_only_for_browser_tasks(self):
        plain = build_automation_prompt("看下日志", cwd="")
        self.assertNotIn("[浏览器任务纪律]", plain)

        browser = build_automation_prompt(
            "用 browser-skill 打开公众号后台；必须实际执行 bsk open，读取后写 JSON。",
            cwd="")
        self.assertIn("[浏览器任务纪律]", browser)
        self.assertIn("VOM", browser)
        self.assertIn("不要 `get-html`", browser)
        self.assertIn("最多 2 次", browser)
        self.assertIn("bsk close", browser)
        self.assertIn("token", browser)

        custom = "[自定义浏览器纪律]\n先 VOM，后 read。"
        text = build_automation_prompt("bsk open 页面", cwd="",
                                       browser_discipline=custom)
        self.assertIn(custom, text)
        self.assertNotIn("[浏览器任务纪律]", text)


if __name__ == "__main__":
    unittest.main()
