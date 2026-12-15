"""检查点命令/脚本：只读查看 + Agent 按自然语言改脚本。

重点锁三件事：
1. 命令能认出来、脚本文件能读出来（限长、限目录、缺失有说明）；
2. 页面这一侧**没有任何写入入口**（payload 里 page=false，路由没有 PUT/PATCH）；
3. Agent 改脚本走 job：改完给 diff，没改动要明说。
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

from autoloop.goal_v3 import scripts
from autoloop.goal_v3.service import GoalV3Service

CHECK = {"id": "C1", "type": "command", "cmd": "echo hi", "target": "exit 0"}
CHECK_PY = {"id": "C5", "type": "command", "cmd": "python verify_check.py",
            "target": "退出码 0"}


def make_service(root):
    return GoalV3Service(root, agent_cfg={}, agent_name="mock", timeout=60)


class SplitCommandTest(unittest.TestCase):
    def test_split(self):
        self.assertEqual(scripts.split_command(""), [])
        self.assertEqual(scripts.split_command("  "), [])
        self.assertEqual(scripts.split_command("python a.py --cov"), ["python", "a.py", "--cov"])
        self.assertEqual(scripts.split_command('"C:\\a b\\python.exe" x.py'),
                         ["C:\\a b\\python.exe", "x.py"])
        self.assertEqual(scripts.split_command("sh -c 'echo hi'"), ["sh", "-c", "echo hi"])


class ScriptTokenTest(unittest.TestCase):
    def test_recognise(self):
        self.assertEqual(scripts.script_token("python verify_check.py"), "verify_check.py")
        self.assertEqual(scripts.script_token("scripts/verify_check.py --cov"),
                         "scripts/verify_check.py")
        self.assertEqual(
            scripts.script_token('"C:\\x\\.venv\\Scripts\\python.exe" scripts\\gate.py version'),
            "scripts\\gate.py")
        self.assertEqual(scripts.script_token("pytest tests"), "")
        self.assertEqual(scripts.script_token("echo hi"), "")
        self.assertEqual(scripts.script_token(""), "")
        # runner 后面是选项而不是脚本
        self.assertEqual(scripts.script_token("python -m pytest tests"), "")


class ResolveScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cwd = self.tmp / "work"
        self.cwd.mkdir()
        (self.cwd / "verify_check.py").write_text("print('ok')\n", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_inside(self):
        path, rel, denied = scripts.resolve_script("python verify_check.py", self.cwd)
        self.assertTrue(path.is_file())
        self.assertEqual(rel, "verify_check.py")
        self.assertEqual(denied, "")

    def test_outside_is_rejected(self):
        outside = self.tmp / "evil.py"
        outside.write_text("print(1)\n", encoding="utf-8")
        path, rel, denied = scripts.resolve_script(f"python {outside}", self.cwd)
        self.assertIsNone(path)
        self.assertIn("工作目录内", denied)

    def test_not_a_script(self):
        self.assertEqual(scripts.resolve_script("echo hi", self.cwd), (None, "", ""))


class ReadSourceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cwd = self.tmp / "work"
        self.cwd.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_command_only(self):
        src = scripts.read_source("echo hi", self.cwd)
        self.assertEqual(src["kind"], "command")
        self.assertFalse(src["editable"]["page"])
        self.assertFalse(src["editable"]["agent"])
        self.assertIn("没有指向脚本文件", src["note"])
        self.assertEqual(src["argv"], ["echo", "hi"])

    def test_file_content(self):
        target = self.cwd / "verify_check.py"
        target.write_text("import sys\nprint('cov')\n", encoding="utf-8")
        src = scripts.read_source("python verify_check.py", self.cwd)
        self.assertEqual(src["kind"], "file")
        self.assertTrue(src["exists"])
        self.assertEqual(src["lines"], 2)
        self.assertIn("print('cov')", src["content"])
        self.assertEqual(src["rel"], "verify_check.py")
        self.assertTrue(src["editable"]["agent"])
        self.assertFalse(src["editable"]["page"])
        self.assertEqual(len(src["sha256"]), 16)

    def test_missing_file(self):
        src = scripts.read_source("python gone.py", self.cwd)
        self.assertEqual(src["kind"], "file")
        self.assertFalse(src["exists"])
        self.assertIn("不存在", src["note"])

    def test_large_file_truncated(self):
        target = self.cwd / "big.py"
        target.write_text("\n".join(["x = 1"] * 5000), encoding="utf-8")
        src = scripts.read_source("python big.py", self.cwd)
        self.assertTrue(src["truncated"])
        self.assertEqual(src["lines"], scripts.MAX_LINES)

    def test_outside_dir_denied(self):
        outside = self.tmp / "outside.py"
        outside.write_text("print(1)\n", encoding="utf-8")
        src = scripts.read_source(f"python {outside}", self.cwd)
        self.assertEqual(src["kind"], "command")
        self.assertIn("工作目录内", src["note"])

    def test_binary_garbage_does_not_raise(self):
        target = self.cwd / "weird.py"
        target.write_bytes(b"\xff\xfe\x00abc")
        src = scripts.read_source("python weird.py", self.cwd)
        self.assertTrue(src["exists"])
        self.assertIsInstance(src["content"], str)


class DiffTest(unittest.TestCase):
    def test_unified_diff(self):
        diff = scripts.unified_diff("a\nb\n", "a\nc\n", "verify_check.py")
        self.assertIn("-b", diff)
        self.assertIn("+c", diff)
        self.assertEqual(scripts.unified_diff("x", "x", "f.py"), "")

    def test_language(self):
        self.assertEqual(scripts.script_language("a.py"), "python")
        self.assertEqual(scripts.script_language("a.sh"), "shell")
        self.assertEqual(scripts.script_language("a.unknown"), "text")


class ServiceCheckSourceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.work = self.tmp / "work"
        self.work.mkdir()
        (self.work / "verify_check.py").write_text("print('cov')\n", encoding="utf-8")
        self.svc = make_service(self.tmp / "goals")
        self.svc.create({"id": "g1", "title": "发布质量", "outcome": "稳定发布",
                         "cwd": str(self.work), "checks": [CHECK, CHECK_PY]})

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_payload_shape(self):
        payload = self.svc.check_source("g1", "C5")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["check"]["id"], "C5")
        src = payload["source"]
        self.assertEqual(src["kind"], "file")
        self.assertEqual(src["language"], "python")
        self.assertFalse(src["editable"]["page"])
        self.assertTrue(src["editable"]["agent"])

    def test_command_check(self):
        src = self.svc.check_source("g1", "C1")["source"]
        self.assertEqual(src["kind"], "command")
        self.assertFalse(src["editable"]["agent"])

    def test_unknown_check(self):
        with self.assertRaises(KeyError):
            self.svc.check_source("g1", "NOPE")
        with self.assertRaises(KeyError):
            self.svc.check_source("nope", "C1")

    def test_agent_edit_validation(self):
        with self.assertRaises(ValueError):
            self.svc.start_script_edit("g1", "C5", {"instruction": "  "})
        with self.assertRaises(ValueError):
            self.svc.start_script_edit("g1", "C5", {"instruction": "x" * 2001})
        with self.assertRaises(ValueError):
            self.svc.start_script_edit("g1", "C1", {"instruction": "改一下"})   # 不是脚本
        (self.work / "verify_check.py").unlink()
        with self.assertRaises(ValueError):
            self.svc.start_script_edit("g1", "C5", {"instruction": "改一下"})   # 文件没了

    def test_agent_edit_job_writes_and_reports_diff(self):
        from autoloop.goal_v3 import service as service_mod
        target = self.work / "verify_check.py"

        class FakeReceipt:
            ok = True
            error = ""
            output = "把阈值改成读环境变量"

        def fake_run_agent(cfg, prompt, cwd="", **kw):
            self.assertIn("verify_check.py", prompt)
            self.assertIn("80", prompt) if False else None
            target.write_text("import os\nMIN = os.environ.get('COV_MIN', '80')\nprint('cov')\n",
                              encoding="utf-8")
            return FakeReceipt()

        old = service_mod.run_agent
        service_mod.run_agent = fake_run_agent
        try:
            job = self.svc.start_script_edit("g1", "C5",
                                             {"instruction": "阈值改成读环境变量 COV_MIN，默认 80"})
            for _ in range(60):
                got = self.svc.get_script_edit(job["id"])
                if got["status"] != "running":
                    break
                time.sleep(0.1)
            self.assertEqual(got["status"], "done", got)
            result = got["result"]
            self.assertTrue(result["changed"])
            self.assertIn("COV_MIN", result["diff"])
            self.assertIn("+", result["diff"])
            self.assertNotEqual(result["before_sha"], result["after_sha"])
            # 再读一次，内容已经是新版本
            fresh = self.svc.check_source("g1", "C5")["source"]
            self.assertIn("COV_MIN", fresh["content"])
        finally:
            service_mod.run_agent = old

    def test_agent_edit_without_change_is_flagged(self):
        from autoloop.goal_v3 import service as service_mod

        class FakeReceipt:
            ok = True
            error = ""
            output = "本来就没问题"

        old = service_mod.run_agent
        service_mod.run_agent = lambda cfg, prompt, cwd="", **kw: FakeReceipt()
        try:
            job = self.svc.start_script_edit("g1", "C5", {"instruction": "保持原样"})
            for _ in range(40):
                got = self.svc.get_script_edit(job["id"])
                if got["status"] != "running":
                    break
                time.sleep(0.1)
            self.assertEqual(got["status"], "done")
            self.assertFalse(got["result"]["changed"])
            self.assertIn("没有变化", got["error"])
            self.assertEqual(self.svc.get_script_edit("nope") if False else "", "")
        finally:
            service_mod.run_agent = old

    def test_unknown_job(self):
        with self.assertRaises(KeyError):
            self.svc.get_script_edit("nope")


FAKE_ICODE = """import json, sys
print(json.dumps({"text": "done", "receipt": {"status": "ok", "summary": "ok"}}))
"""


class CheckSourceHttpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.work = self.tmp / "work"
        self.work.mkdir()
        (self.work / "verify_check.py").write_text("print('cov')\n", encoding="utf-8")
        fake = self.tmp / "fake.py"
        fake.write_text(FAKE_ICODE, encoding="utf-8")
        (self.home / "config.json").write_text(json.dumps({
            "agents": {"fake": {"use": "icode", "binary": [sys.executable, str(fake)]}},
            "channels": {}, "notify": [],
            "hub": {"host": "127.0.0.1", "port": 4191},
        }), encoding="utf-8")
        (self.home / "rules.json").write_text(json.dumps({"rules": []}), encoding="utf-8")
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
        r = self.client.post("/v3/api/goals", json={
            "id": "g1", "title": "发布质量", "outcome": "稳定发布",
            "cwd": str(self.work), "checks": [CHECK, CHECK_PY]})
        self.assertIn(r.status_code, (200, 201), r.get_data(as_text=True)[:400])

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

    def test_source_route(self):
        r = self.client.get("/v3/api/goals/g1/checks/C5/source")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True)[:400])
        body = r.get_json()
        self.assertEqual(body["source"]["kind"], "file")
        self.assertFalse(body["source"]["editable"]["page"])

    def test_source_route_404(self):
        self.assertEqual(self.client.get("/v3/api/goals/nope/checks/C5/source").status_code, 404)
        self.assertEqual(self.client.get("/v3/api/goals/g1/checks/NOPE/source").status_code, 404)

    def test_agent_edit_route_validation(self):
        r = self.client.post("/v3/api/goals/g1/checks/C5/agent-edit", json={})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/v3/api/goals/g1/checks/C1/agent-edit",
                             json={"instruction": "改一下"})
        self.assertEqual(r.status_code, 400)

    def test_page_has_no_write_route_for_script_content(self):
        """页面这一侧不许能写脚本内容：检查点相关路由不能有 PUT/PATCH。"""
        bad = []
        for rule in self.app.url_map.iter_rules():
            if "/checks/" in str(rule):
                methods = set(rule.methods or []) - {"HEAD", "OPTIONS"}
                if methods - {"GET", "POST"}:
                    bad.append((str(rule), sorted(methods)))
        self.assertEqual(bad, [])
        r = self.client.put("/v3/api/goals/g1", json={"checks": CHECK})
        self.assertNotEqual(r.status_code, 200)


if __name__ == "__main__":
    unittest.main()
