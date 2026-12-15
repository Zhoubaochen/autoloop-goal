"""检查点超时可配：试跑与验收脚本都用配置值，不再是写死的 30 秒。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

from autoloop.config import Config, _check_timeout
from autoloop.goal_v3.service import GoalV3Service
from autoloop.goal_v3.verifier import generate_verify_script


def _sleep(seconds: int, echo: str = "") -> str:
    """跨平台的「睡 N 秒」命令：Windows 的 cmd 没有 sleep，只能用 python 自己睡。"""
    body = f"import time;time.sleep({seconds})"
    if echo:
        body += f";print('{echo}')"
    return f'"{sys.executable}" -c "{body}"'


class TestCheckTimeoutConfig(unittest.TestCase):
    def test_default_and_clamp(self):
        self.assertEqual(_check_timeout(None), 300)
        self.assertEqual(_check_timeout(""), 300)
        self.assertEqual(_check_timeout("abc"), 300)
        self.assertEqual(_check_timeout(0), 300)
        self.assertEqual(_check_timeout(1), 5)      # 太小抬到下限
        self.assertEqual(_check_timeout(999999), 86400)  # 太大压到上限
        self.assertEqual(_check_timeout("600"), 600)

    def test_config_load(self):
        tmp = Path(tempfile.mkdtemp(prefix="ct-cfg-"))
        (tmp / "config.json").write_text(
            json.dumps({"checkTimeout": 900}), encoding="utf-8")
        cfg = Config.load(tmp / "config.json")
        self.assertEqual(cfg.check_timeout, 900)

    def test_config_missing_keeps_default(self):
        tmp = Path(tempfile.mkdtemp(prefix="ct-cfg2-"))
        cfg = Config.load(tmp / "config.json")
        self.assertEqual(cfg.check_timeout, 300)


class TestCheckTimeoutRuntime(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ct-run-"))
        self.cwd = self.tmp / "w"
        self.cwd.mkdir()

    def _svc(self, seconds):
        return GoalV3Service(self.tmp / "goals", {}, "fake", timeout=3600,
                             check_timeout=seconds)

    def test_trial_run_uses_configured_timeout(self):
        """配 5 秒（下限）、命令睡 8 秒：必须按 5 秒判超时，而不是等旧的 30 秒。"""
        svc = self._svc(5)
        r = svc.test_check({"cwd": str(self.cwd), "type": "command",
                            "cmd": _sleep(8), "target": "ok"})
        self.assertFalse(r["ok"])
        self.assertIn("超时", r["stderr"])
        self.assertIn("5s", r["stderr"])
        self.assertLess(r["duration_ms"], 8000)

    def test_trial_run_allows_long_command(self):
        """配 30 秒，睡 5 秒的命令能跑完——不会因为旧的 30 秒硬限制被误杀。"""
        svc = self._svc(30)
        r = svc.test_check({"cwd": str(self.cwd), "type": "command",
                            "cmd": _sleep(5, "done"), "target": "ok"})
        self.assertTrue(r["ok"])
        self.assertIn("done", r["stdout"])

    def test_setter_live(self):
        svc = self._svc(30)
        svc.set_check_timeout(120)
        self.assertEqual(svc.check_timeout, 120)
        svc.set_check_timeout(0)   # 0 视为没填，回到默认 300
        self.assertEqual(svc.check_timeout, 300)

    def test_verify_script_embeds_timeout(self):
        checks = [{"id": "C1", "type": "command", "cmd": _sleep(1),
                   "target": "ok"}]
        script = generate_verify_script(checks, str(self.cwd), timeout=600)
        self.assertIn("TIMEOUT = 600", script)
        # 下限保护：给 1 秒也至少 10 秒，避免脚本一启动就自杀
        script = generate_verify_script(checks, str(self.cwd), timeout=1)
        self.assertIn("TIMEOUT = 10", script)


if __name__ == "__main__":
    unittest.main()
