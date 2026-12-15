"""检查点虚拟环境：命令里的 python 落到配置的 venv，配置改了立即生效，坏路径不静默跑。"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

from autoloop import venv
from autoloop.goal_v3.service import GoalV3Service


def _fake_venv(root: Path) -> Path:
    """造一个最小虚拟环境：bin/python3 是真解释器的包装，额外打一行 VENV-USED 到 stderr。"""
    venv = root / "venv"
    (venv / "bin").mkdir(parents=True)
    shim = venv / "bin" / "python3"
    shim.write_text(
        "#!/bin/sh\n"
        "echo VENV-USED >&2\n"
        f'exec "{sys.executable}" "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return venv


def _real_venv(root: Path) -> Path:
    """真虚拟环境（--without-pip，快）：sys.prefix 会指向它，能验证解释器真被换掉。"""
    import subprocess

    target = root / "realvenv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(target)],
                   check=True, capture_output=True, timeout=120)
    return target


class TestCheckVenv(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="check-venv-"))
        venv.configure("")
        self.cwd = self.tmp / "workspace"
        self.cwd.mkdir()
        self.svc = GoalV3Service(self.tmp / "goals", {}, "fake", timeout=30)

    def test_no_venv_keeps_legacy_behaviour(self):
        runner = self.svc.check_env()
        self.assertEqual(runner["error"], "")
        self.assertEqual(runner["python"], sys.executable)
        self.assertIsNone(runner["env"])

    def test_command_runs_inside_configured_venv(self):
        venv = _fake_venv(self.tmp)
        self.svc.set_python_venv(str(venv))
        result = self.svc.test_check({
            "cwd": str(self.cwd), "type": "command",
            "cmd": 'python3 -c "print(1)"', "target": "退出码 0",
        })
        self.assertTrue(result["ok"], result)
        self.assertIn("VENV-USED", result["stderr"])
        runner = self.svc.check_env()
        self.assertEqual(runner["python"], str(venv / "bin" / "python3"))
        self.assertEqual(runner["env"]["VIRTUAL_ENV"], str(venv))
        parts = runner["env"]["PATH"].split(os.pathsep)
        self.assertIn(str(venv / "bin"), parts)
        # 这个假环境只有 bin/python3，命令里写 python 也必须能用
        result2 = self.svc.test_check({
            "cwd": str(self.cwd), "type": "command",
            "cmd": 'python -c "print(2)"', "target": "退出码 0",
        })
        self.assertTrue(result2["ok"], result2)
        self.assertIn("VENV-USED", result2["stderr"])

    def test_verify_script_commands_run_inside_venv(self):
        """正式验收脚本里的命令继承 venv 环境，生成物本身不写死 venv 路径。"""
        import json
        import subprocess

        from autoloop.goal_v3.verifier import generate_verify_script

        venv = _fake_venv(self.tmp)
        script = self.tmp / "verify.py"
        code = generate_verify_script(
            [{"id": "C1", "type": "metric", "cmd": 'python3 -c "print(1)"',
              "target": "<= 2"}], str(self.cwd))
        script.write_text(code, encoding="utf-8")
        self.assertNotIn(str(venv), code)

        self.svc.set_python_venv(str(venv))
        runner = self.svc.check_env()
        out = self.tmp / "evidence.json"
        proc = subprocess.run([runner["python"], str(script), str(out)],
                              cwd=str(self.cwd), capture_output=True, text=True,
                              env=runner["env"], timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        evidence = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(evidence["verdict"], "met")
        check = evidence["checks"][0]
        self.assertTrue(str(check["observed"]).startswith("1"))
        self.assertIn("VENV-USED", check.get("stderr") or "")

    def test_broken_venv_fails_loudly(self):
        self.svc.set_python_venv(str(self.tmp / "missing"))
        runner = self.svc.check_env()
        self.assertIn("找不到解释器", runner["error"])
        with self.assertRaises(ValueError) as ctx:
            self.svc.test_check({
                "cwd": str(self.cwd), "type": "command",
                "cmd": 'python3 -c "print(1)"', "target": "退出码 0",
            })
        self.assertIn("虚拟环境不可用", str(ctx.exception))

    def test_agent_process_inherits_venv(self):
        """Agent 自己跑 python 脚本时，PATH 里的 python3 也是容器里的虚拟环境。"""
        from autoloop.agent import run_agent

        venv_dir = _real_venv(self.tmp)
        venv.configure(str(venv_dir))
        out = self.cwd / "prefix.txt"
        cfg = {"command": ["sh", "-c",
                           'python3 -c "import sys;print(sys.prefix)" > prefix.txt; echo done'],
               "timeout": 30}
        run_agent(cfg, "x", cwd=str(self.cwd), allow_repair=False, timeout=30)
        self.assertIn(str(venv_dir), out.read_text(encoding="utf-8"))

    def test_broken_venv_only_warns_for_agent(self):
        """Agent 侧坏路径只告警不阻断（检查点才硬报错）。"""
        venv.configure(str(self.tmp / "missing"))
        env, err = venv.env({"PATH": "/usr/bin"})
        self.assertIn("找不到解释器", err)
        self.assertEqual(env["PATH"], "/usr/bin")

    def test_prompt_tells_agent_about_env(self):
        """提示词里明确告诉 Agent 用这个环境，避免它自己另建 venv。"""
        real = _real_venv(self.tmp)
        venv.configure(str(real))
        note = venv.prompt_note()
        self.assertIn(str(real), note)
        self.assertIn("不要自己新建", note)
        self.assertIn("pip install", note)
        venv.configure("")
        self.assertEqual(venv.prompt_note(), "")

    def test_agent_prompt_carries_env_note(self):
        from autoloop.agent import run_agent

        real = _real_venv(self.tmp)
        venv.configure(str(real))
        prompt = "printf '%s' \"$0\" > seen.txt; echo done"
        cfg = {"command": ["sh", "-c", prompt], "timeout": 30}
        run_agent(cfg, "原始任务正文", cwd=str(self.cwd), allow_repair=False, timeout=30)
        seen = (self.cwd / "seen.txt").read_text(encoding="utf-8")
        self.assertIn("[Python 环境]", seen)
        self.assertIn(str(real), seen)
        self.assertIn("原始任务正文", seen)

    def test_config_reads_python_venv(self):
        from autoloop.config import Config
        path = self.tmp / "config.json"
        path.write_text('{"agents": {}}', encoding="utf-8")
        cfg = Config.load(path)
        self.assertEqual(getattr(cfg, "python_venv", "x"), "")
        path.write_text('{"agents": {}, "pythonVenv": "~/venv"}', encoding="utf-8")
        cfg2 = Config.load(path)
        self.assertEqual(cfg2.python_venv, str(Path("~/venv").expanduser()))


if __name__ == "__main__":
    unittest.main()
