"""v3 最小闭环：保存定义 → 一次 iCode → session 变更 → 独立 verify → verdict。"""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FAKE_ICODE = '''#!/usr/bin/env python3
import json, sys
prompt = " ".join(sys.argv)
if "验收脚本生成器" in prompt or "生成验收脚本" in prompt:
    if "脚本语言：Shell" in prompt:
        print(json.dumps({
            "filename": "verify_check.sh",
            "command": "bash verify_check.sh",
            "target": "退出码 0",
            "script": "#!/bin/sh\\nset -eu\\necho ok\\nexit 0\\n",
            "notes": "Shell 检查命令可运行且退出码为 0",
        }, ensure_ascii=False))
    else:
        print(json.dumps({
            "filename": "verify_check.py",
            "command": "python3 verify_check.py",
            "target": "退出码 0",
            "script": "import sys\\nprint('ok')\\nsys.exit(0)\\n",
            "notes": "检查命令可运行且退出码为 0",
        }, ensure_ascii=False))
else:
    print(json.dumps({"session_id": "s1", "result": "已完成：p95=112ms，报告已更新。"}, ensure_ascii=False))
'''


class GoalV3Test(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"; self.home.mkdir()
        self.work = self.tmp / "work"; self.work.mkdir()
        (self.work / "value.txt").write_text("p95=112ms\n", encoding="utf-8")
        (self.work / "out.txt").write_text("ok\n", encoding="utf-8")
        self.chrys = self.tmp / "chrys"
        sdir = self.chrys / "sessions" / "s1"
        (sdir / "mutations").mkdir(parents=True)
        (sdir / "session.json").write_text(json.dumps({
            "meta": {"session_id": "s1"},
            "state": {
                "messages": [
                    {"role": "user", "contents": [{"type": "text", "text": "执行任务"}]},
                    {"role": "assistant", "contents": [{"type": "function_call",
                     "call_id": "call_1", "name": "write_file",
                     "arguments": "{\"path\": \"out.txt\"}",
                     "additional_properties": {"_chrys_timing": {
                         "started_at": "2026-11-28T10:00:00",
                         "duration_ms": 120}}}],
                     "additional_properties": {}},
                    {"role": "tool", "contents": [{"type": "function_result",
                     "call_id": "call_1", "exception": None, "result": "已写入"}]},
                    {"role": "assistant", "contents": [{"type": "text", "text": "已完成"}],
                     "additional_properties": {}},
                ],
                "chrys_mutations": {"turns": [{"turn_id": "t1", "mutations": [
                    {"path": str(self.work / "out.txt"), "operation": "create",
                     "source": "write_file", "tool_call_id": "call_1",
                     "timestamp": "2026-11-28T10:00:00"}
                ], "detection_truncated": False}]},
            },
        }, ensure_ascii=False), encoding="utf-8")
        self.fake = self.tmp / "fake_icode"
        self.fake.write_text(FAKE_ICODE, encoding="utf-8")
        self.fake.chmod(self.fake.stat().st_mode | stat.S_IEXEC)
        (self.home / "rules.json").write_text(json.dumps({"rules": []}), encoding="utf-8")
        (self.home / "config.json").write_text(json.dumps({
            "agents": {"fake": {"use": "icode",
                                "binary": [sys.executable, str(self.fake)],
                                "timeout": 30}},
            "channels": {}, "notify": [],
            "hub": {"host": "127.0.0.1", "port": 4189},
        }), encoding="utf-8")
        self.old_home = os.environ.get("AGENT_AUTOLOOP_HOME")
        self.old_chrys = os.environ.get("CHRYS_SESSION_ROOT_DIR")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        os.environ["CHRYS_SESSION_ROOT_DIR"] = str(self.chrys)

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
        if self.old_home is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self.old_home
        if self.old_chrys is None:
            os.environ.pop("CHRYS_SESSION_ROOT_DIR", None)
        else:
            os.environ["CHRYS_SESSION_ROOT_DIR"] = self.old_chrys
        self.store.close()

    def wait_goal(self, goal_id, statuses, timeout=8.0):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            r = self.client.get(f"/v3/api/goals/{goal_id}")
            self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
            last = r.get_json()
            if last["goal"]["status"] in statuses:
                return last
            time.sleep(0.15)
        self.fail(f"等待目标状态超时，最后状态: {last and last['goal']['status']}")

    def test_page_and_closed_loop(self):
        r = self.client.get("/v3/")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        for marker in ("目标定义", "iCode 执行", "选择工作目录", "Agent 复核", "确认归档", "Agent 生成", "脚本语言", "手动试跑", "stdout/stderr 不参与判定", "规则含义", "编号自动生成", "Agent 运行目录", "脚本存放目录", "不会改目标工作目录", "目标列表", "已归档", "Mock 请求", "执行轮次", "复制", "删除", "编辑定义", "保存修改", 'id="listTabs"', 'class="autotab'):
            self.assertIn(marker, html)

        body = {
            "id": "g1", "title": "搜索延迟", "outcome": "p95 降到 120ms 以下",
            "cwd": str(self.work), "checks": [
                {"id": "C1", "type": "command",
                 "cmd": f'"{sys.executable}" -c "raise SystemExit(0)"', "target": "退出码 0",
                 "description": "命令能正常退出"},
                {"id": "C2", "type": "metric",
                 "cmd": f'"{sys.executable}" -c "print(open(\'value.txt\', encoding=\'utf-8\').read())"',
                 "target": "< 120ms"},
                {"id": "C3", "type": "file", "cmd": "out.txt", "target": "存在",
                 "dependsOn": ["C2"]},
            ],
        }
        r = self.client.post("/v3/api/goals", json=body)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()["goal"]["status"], "ready")
        self.assertTrue(r.get_json()["goal"]["snapshot"])
        self.assertEqual(r.get_json()["goal"]["checks"][0]["description"], "命令能正常退出")
        self.assertEqual(r.get_json()["goal"]["checks"][1]["description"], "")

        r = self.client.post("/v3/api/goals/g1/run", json={})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        p = self.wait_goal("g1", {"executed", "failed"})
        self.assertEqual(p["run"]["status"], "executed", p)
        self.assertEqual(p["run"]["session"], "s1")
        self.assertTrue(any(c["path"] == "out.txt" for c in p["run"]["changes"]),
                        p["run"]["changes"])
        proc = p["run"]["process"]
        self.assertEqual([x["kind"] for x in proc], ["tool", "text"])
        self.assertEqual(proc[0]["name"], "write_file")
        self.assertEqual(proc[0]["status"], "ok")
        self.assertEqual(proc[0]["duration_ms"], 120)
        self.assertEqual(proc[0]["at"], "2026-11-28T10:00:00")

        r = self.client.post("/v3/api/goals/g1/verify", json={})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        p = self.wait_goal("g1", {"awaiting_user", "not_met"})
        self.assertEqual(p["goal"]["status"], "awaiting_user")
        self.assertEqual(p["run"]["verify"]["verdict"], "met")
        self.assertEqual(p["run"]["review"]["status"], "not_run")
        self.assertEqual([c["status"] for c in p["run"]["verify"]["checks"]],
                         ["pass", "pass", "pass"])
        self.assertTrue(p["evidence"]["checks"])

        # 用户可以不跑 Agent 复核，直接拍板归档；这是明确允许的路径。
        r = self.client.post("/v3/api/goals/g1/approve", json={})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        p = r.get_json()
        self.assertEqual(p["goal"]["status"], "archived")
        self.assertEqual(p["run"]["review"]["status"], "approved")
        self.assertFalse(p["run"]["review"]["decided_with_report"])

    def test_optional_agent_review_and_reject_keep_script_evidence(self):
        body = {
            "id": "g3", "title": "可选复核", "outcome": "文件生成",
            "cwd": str(self.work), "checks": [
                {"id": "C1", "type": "file", "cmd": "out.txt", "target": "存在"},
            ],
        }
        self.assertEqual(self.client.post("/v3/api/goals", json=body).status_code, 200)
        self.client.post("/v3/api/goals/g3/run", json={})
        self.wait_goal("g3", {"executed", "failed"})
        self.client.post("/v3/api/goals/g3/verify", json={})
        p = self.wait_goal("g3", {"awaiting_user", "not_met"})
        self.assertEqual(p["goal"]["status"], "awaiting_user")

        # Agent 复核是可选按钮；触发后给出报告，但仍回到用户拍板。
        r = self.client.post("/v3/api/goals/g3/review", json={})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        p = self.wait_goal("g3", {"awaiting_user"})
        self.assertEqual(p["run"]["review"]["status"], "done", p["run"].get("review"))
        self.assertTrue(p["run"]["review"]["report"])
        self.assertEqual(p["run"]["verify"]["verdict"], "met")

        r = self.client.post("/v3/api/goals/g3/reject", json={"note": "报告没有覆盖目录结构"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        p = r.get_json()
        self.assertEqual(p["goal"]["status"], "rejected")
        self.assertEqual(p["run"]["review"]["status"], "rejected")
        self.assertTrue(p["run"]["review"]["decided_with_report"])
        self.assertTrue(p["evidence"]["checks"])

    def test_agent_generates_script_and_fills_a_check(self):
        r = self.client.post("/v3/api/acceptance/generate", json={
            "description": "检查 out.txt 能被执行，且退出码为 0",
            "title": "生成脚本", "outcome": "验证生成",
            "cwd": str(self.work), "checks": [],
        })
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        job_id = r.get_json()["job"]["id"]
        last = None
        for _ in range(30):
            last = self.client.get(f"/v3/api/acceptance/generate/{job_id}").get_json()["job"]
            if last["status"] in {"done", "failed"}:
                break
            time.sleep(0.1)
        self.assertEqual(last["status"], "done", last)
        result = last["result"]
        self.assertEqual(result["filename"], "verify_check.py")
        self.assertEqual(result["command"], "python3 verify_check.py")
        self.assertEqual(result["target"], "退出码 0")
        self.assertIn("print", result["script"])

        r = self.client.post("/v3/api/acceptance/script", json={
            "cwd": str(self.work), "filename": result["filename"],
            "script": result["script"],
        })
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        path = Path(r.get_json()["path"])
        self.assertEqual(path.parent, self.work.resolve())
        self.assertTrue(path.is_file())
        self.assertIn("print", path.read_text(encoding="utf-8"))

        # 不允许目录穿越，也不允许覆盖已有脚本。
        r = self.client.post("/v3/api/acceptance/script", json={
            "cwd": str(self.work), "filename": "../evil.py", "script": "print(1)\n",
        })
        self.assertEqual(r.status_code, 400)

    def test_agent_generation_supports_shell_scripts(self):
        if os.name == "nt":
            self.skipTest("Windows 没有 chmod/bash；shell 脚本与可执行位在 Linux/Kylin 上验证")
        r = self.client.post("/v3/api/acceptance/generate", json={
            "description": "用 shell 检查 out.txt 非空",
            "title": "Shell 生成", "outcome": "验证 shell 脚本",
            "cwd": str(self.work), "checks": [], "language": "shell",
        })
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        job_id = r.get_json()["job"]["id"]
        last = None
        for _ in range(30):
            last = self.client.get(f"/v3/api/acceptance/generate/{job_id}").get_json()["job"]
            if last["status"] in {"done", "failed"}:
                break
            time.sleep(0.1)
        self.assertEqual(last["status"], "done", last)
        result = last["result"]
        self.assertEqual(result["language"], "shell")
        self.assertEqual(result["filename"], "verify_check.sh")
        self.assertEqual(result["command"], "bash verify_check.sh")
        self.assertTrue(result["script"].startswith("#!/bin/sh"))

        r = self.client.post("/v3/api/acceptance/script", json={
            "cwd": str(self.work), "filename": result["filename"],
            "script": result["script"], "language": "shell",
        })
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        path = Path(r.get_json()["path"])
        self.assertTrue(path.is_file())
        self.assertTrue(path.stat().st_mode & stat.S_IXUSR)
        # 语言与扩展名必须匹配，避免 shell 内容写成 .py。
        r = self.client.post("/v3/api/acceptance/script", json={
            "cwd": str(self.work), "filename": "wrong.py",
            "script": "echo ok\n", "language": "shell",
        })
        self.assertEqual(r.status_code, 400)

    def test_manual_check_test_returns_exit_code_and_output(self):
        r = self.client.post("/v3/api/acceptance/test", json={
            "cwd": str(self.work), "type": "command",
            "cmd": f'"{sys.executable}" -c "print(\'hello\', end=\'\')"',
            "target": "退出码 0",
        })
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        result = r.get_json()["result"]
        self.assertTrue(result["ok"])
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["stdout"], "hello")

        r = self.client.post("/v3/api/acceptance/test", json={
            "cwd": str(self.work), "type": "command",
            "cmd": f'"{sys.executable}" -c "import sys;sys.stderr.write(\'bad\');sys.exit(3)"',
            "target": "退出码 0",
        })
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        result = r.get_json()["result"]
        self.assertFalse(result["ok"])
        self.assertEqual(result["exit_code"], 3)
        self.assertIn("bad", result["stderr"])

        r = self.client.post("/v3/api/acceptance/test", json={
            "cwd": str(self.work), "type": "file",
            "cmd": "out.txt", "target": "存在且非空",
        })
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        result = r.get_json()["result"]
        self.assertTrue(result["ok"])
        self.assertEqual(result["kind"], "file")

        (self.work / "chart.txt").write_text("chart", encoding="utf-8")
        r = self.client.post("/v3/api/acceptance/test", json={
            "cwd": str(self.work), "type": "file",
            "cmd": "out.txt, chart.txt", "target": "存在且非空",
        })
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        result = r.get_json()["result"]
        self.assertTrue(result["ok"])
        self.assertIn("2 个文件都存在且非空", result["stdout"])

    def test_dirs_api_lists_only_directories(self):
        (self.work / "sub").mkdir()
        r = self.client.get("/v3/api/dirs", query_string={"path": str(self.work)})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        body = r.get_json()
        self.assertTrue(body["ok"])
        self.assertIn("sub", [x["name"] for x in body["dirs"]])
        self.assertEqual(body["path"], str(self.work.resolve()))

        r = self.client.get("/v3/api/dirs", query_string={"path": str(self.work / "out.txt")})
        self.assertEqual(r.status_code, 400)
        self.assertIn("不是目录", r.get_json()["error"])

    def test_failed_check_is_not_met_and_evidence_is_script_output(self):
        body = {
            "id": "g2", "title": "会失败的目标", "outcome": "不达标",
            "cwd": str(self.work), "checks": [
                {"id": "C1", "type": "metric",
                 "cmd": f'"{sys.executable}" -c "print(open(\'value.txt\', encoding=\'utf-8\').read())"',
                 "target": "< 100ms"},
            ],
        }
        r = self.client.post("/v3/api/goals", json=body)
        self.assertEqual(r.status_code, 200)
        self.client.post("/v3/api/goals/g2/run", json={})
        self.wait_goal("g2", {"executed", "failed"})
        self.client.post("/v3/api/goals/g2/verify", json={})
        p = self.wait_goal("g2", {"met", "not_met"})
        self.assertEqual(p["goal"]["status"], "not_met")
        self.assertEqual(p["evidence"]["checks"][0]["status"], "fail")
        self.assertIn("p95=112ms", p["evidence"]["checks"][0]["stdout"])

    def test_rejection_note_is_carried_into_next_run(self):
        from autoloop.goal_v3.service import GoalV3Service
        svc = GoalV3Service(self.tmp / "feedback-goals", {}, "fake", timeout=30)
        svc.create({
            "id": "gfb", "title": "带反馈目标", "outcome": "产出报告",
            "cwd": str(self.work), "checks": [
                {"id": "C1", "type": "command", "cmd": "true",
                 "target": "退出码 0", "dependsOn": []},
            ],
        })
        raw = svc.store.load("gfb")
        raw.update({"status": "rejected", "run_no": 1, "reject": {
            "run": 1, "note": "PPT 缺少风险页，请补两页风险与应对",
            "decided_at": "2026-11-28T10:00:00+08:00",
        }})
        svc.store.save_goal(raw)
        captured = {}

        def fake(*args, **kwargs):
            captured["prompt"] = args[1]
            return SimpleNamespace(ok=True, error="", output="done", session_id="")

        with patch("autoloop.goal_v3.service.run_agent", side_effect=fake):
            svc.start_run("gfb")
            deadline = time.time() + 8
            while time.time() < deadline:
                if (svc.store.load("gfb") or {}).get("status") == "executed":
                    break
                time.sleep(0.1)
        run = svc.store.read_run("gfb", 2)
        self.assertEqual(run["feedback"]["from_run"], 1)
        self.assertIn("PPT 缺少风险页", run["feedback"]["note"])
        self.assertIn("PPT 缺少风险页，请补两页风险与应对", captured["prompt"])
        self.assertIn("这一轮必须针对上述原因修正", captured["prompt"])

    def test_not_met_retry_note_and_previous_failure_enter_prompt(self):
        from autoloop.goal_v3.service import GoalV3Service
        svc = GoalV3Service(self.tmp / "retry-goals", {}, "fake", timeout=30)
        svc.create({
            "id": "gnm", "title": "未通过重跑目标", "outcome": "拿到截图",
            "cwd": str(self.work), "checks": [
                {"id": "C1", "type": "command", "cmd": "true",
                 "target": "退出码 0", "dependsOn": []},
            ],
        })
        raw = svc.store.load("gnm")
        raw.update({"status": "not_met", "run_no": 1})
        svc.store.save_goal(raw)
        svc.store.save_run("gnm", 1, {
            "run": 1, "status": "verified", "error": "",
            "changes": [{"op": "修改", "path": str(self.work / "out.txt"),
                          "source": "write_file"}],
            "output": "上一轮没有拿到截图",
            "verify": {"verdict": "not_met", "reason": "至少一项检查未通过。",
                       "checks": [{"id": "C1", "status": "fail", "observed": "退出码 9009"}]},
        })
        captured = {}

        def fake(*args, **kwargs):
            captured["prompt"] = args[1]
            return SimpleNamespace(ok=True, error="", output="done", session_id="")

        with patch("autoloop.goal_v3.service.run_agent", side_effect=fake):
            svc.start_run("gnm", {"note": "缺少后台授权，不要伪造截图"})
            deadline = time.time() + 8
            while time.time() < deadline:
                if (svc.store.load("gnm") or {}).get("status") == "executed":
                    break
                time.sleep(0.1)
        run = svc.store.read_run("gnm", 2)
        self.assertEqual(run["feedback"]["source"], "user_retry")
        self.assertIn("缺少后台授权，不要伪造截图", captured["prompt"])
        self.assertIn("用户补充原因", captured["prompt"])
        self.assertIn("上一轮未通过项", captured["prompt"])
        self.assertIn("退出码 9009", captured["prompt"])
        self.assertIn("上一轮交付说明", captured["prompt"])

    def test_goal_list_copy_delete_and_run_history(self):
        body = {
            "id": "glist", "title": "列表目标", "outcome": "验证列表操作",
            "cwd": str(self.work), "checks": [
                {"id": "C1", "type": "file", "cmd": "out.txt", "target": "存在"},
            ],
        }
        r = self.client.post("/v3/api/goals", json=body)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))

        r = self.client.post("/v3/api/goals/glist/copy", json={"id": "glist-copy"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        copied = r.get_json()
        self.assertEqual(copied["goal"]["id"], "glist-copy")
        self.assertEqual(copied["goal"]["status"], "ready")
        self.assertEqual(copied["goal"]["run_no"], 0)
        self.assertEqual(copied["goal"]["checks"][0]["cmd"], "out.txt")
        self.assertEqual(copied["goal"]["checks"][0]["target"], "存在")
        self.assertIsNone(copied["run"])

        edited = {
            "id": "glist-copy", "title": "复制后改过", "outcome": "复制后可以改定义",
            "cwd": str(self.work), "checks": [
                {"id": "C1", "type": "file", "cmd": "changed.txt", "target": "非空"},
            ],
        }
        r = self.client.put("/v3/api/goals/glist-copy", json=edited)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        after = r.get_json()["goal"]
        self.assertEqual(after["title"], "复制后改过")
        self.assertEqual(after["checks"][0]["cmd"], "changed.txt")
        self.assertEqual(after["checks"][0]["target"], "非空")
        self.assertNotEqual(after["snapshot"], copied["goal"]["snapshot"])

        r = self.client.get("/v3/api/goals")
        self.assertEqual(r.status_code, 200)
        rows = {g["id"]: g for g in r.get_json()["goals"]}
        self.assertIn("glist-copy", rows)
        self.assertEqual(rows["glist-copy"]["reject_count"], 0)

        r = self.client.post("/v3/api/goals/glist/run", json={})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.wait_goal("glist", {"executed", "failed"})
        from autoloop.goal_v3.service import GoalV3Service
        svc = GoalV3Service(self.tmp / "goals", {}, "fake", timeout=30)
        svc.store.save_run("glist", 1, {
            "run": 1, "status": "executed", "started_at": "2026-11-28T10:00:00+08:00",
            "ended_at": "2026-11-28T10:01:00+08:00", "duration_sec": 60,
            "changes": [{"op": "修改", "path": "out.txt"}],
            "verify": {"status": "done", "verdict": "met", "reason": "全部通过"},
            "review": {"status": "rejected", "user_note": "封面不够清楚",
                       "decided_at": "2026-11-28T10:05:00+08:00"},
        })
        r = self.client.get("/v3/api/goals/glist/runs")
        self.assertEqual(r.status_code, 200)
        runs = r.get_json()["runs"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["run"], 1)
        self.assertEqual(runs[0]["status"], "executed")
        self.assertEqual(runs[0]["verify"]["verdict"], "met")
        self.assertEqual(runs[0]["review"]["status"], "rejected")
        self.assertEqual(runs[0]["review"]["user_note"], "封面不够清楚")

        r = self.client.get("/v3/api/goals")
        rows = {g["id"]: g for g in r.get_json()["goals"]}
        self.assertEqual(rows["glist"]["reject_count"], 1)

        r = self.client.delete("/v3/api/goals/glist-copy")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertTrue(r.get_json()["deleted"])
        self.assertEqual(self.client.get("/v3/api/goals/glist-copy").status_code, 404)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertTrue(r.get_json()["deleted"])
        self.assertEqual(self.client.get("/v3/api/goals/glist-copy").status_code, 404)

    def test_menu_points_to_v3_and_legacy_v2_is_gone(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn('href="/v3/"', html)
        self.assertNotIn('id="panel-workbench"', html)
        self.assertNotIn('id="panel-goals"', html)
        for js in ("goals.js", "goal-model.js", "workbench.js"):
            self.assertNotIn(js + "?", html)
        self.assertEqual(self.client.get("/v2/").status_code, 404)


if __name__ == "__main__":
    unittest.main()
