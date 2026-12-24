"""iCode 的 -a（角色）与 -C（工作目录）怎么落到真实命令上。

用户要能在建定时任务时选角色（Code/Explore/General/QA）和工作目录，
所以这里既测模板拼装，也测真的把参数交给进程。
"""

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autoloop.agent import build_argv, resolve_argv, run_agent
from autoloop.config import ICODE_AGENTS, normalize_icode_agent


FAKE_ICODE = '''#!/usr/bin/env python3
import os, sys
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "argv.txt"), "w", encoding="utf-8") as f:
    f.write("\\n".join(sys.argv[1:]))
print("做完了，没有要请示的事")
print("```agent-autoloop")
print("{}")
print("```")
'''


class TestAgentArgv(unittest.TestCase):
    def test_icode_agents_are_four(self):
        self.assertEqual(ICODE_AGENTS, ("Code", "Explore", "General", "QA"))
        self.assertEqual(normalize_icode_agent("explore"), "Explore")
        self.assertEqual(normalize_icode_agent("QA"), "QA")
        self.assertEqual(normalize_icode_agent("乱写"), "")
        self.assertEqual(normalize_icode_agent(""), "")

    def test_icode_template_has_agent_and_cwd(self):
        argv = resolve_argv({"use": "icode"}, "看看日志", "Explore", "/w/proj")
        self.assertEqual(argv, ["icode", "run", "看看日志", "-a", "Explore",
                                "-C", "/w/proj", "-q"])

    def test_no_cwd_drops_c_flag(self):
        """没填 cwd 时不能留一个空的 -C 参数，iCode 会当成空目录报错。"""
        argv = resolve_argv({"use": "icode"}, "p", "QA", "")
        self.assertEqual(argv, ["icode", "run", "p", "-a", "QA", "-q"])
        self.assertNotIn("-C", argv)

    def test_agent_defaults_to_code(self):
        argv = resolve_argv({"use": "icode"}, "p", "", "/w")
        self.assertEqual(argv[3:5], ["-a", "Code"])

    def test_cfg_default_agent_wins_when_rule_silent(self):
        argv = resolve_argv({"use": "icode", "agent": "General"}, "p", "", "")
        self.assertEqual(argv[3:5], ["-a", "General"])

    def test_rule_agent_wins_over_cfg(self):
        argv = resolve_argv({"use": "icode", "agent": "General"}, "p", "QA", "")
        self.assertEqual(argv[3:5], ["-a", "QA"])

    def test_command_template_placeholders(self):
        cmd = ["icode", "run", "{prompt}", "-a", "{agent}", "-C", "{cwd}", "-q"]
        argv = resolve_argv({"use": "command", "command": cmd}, "p", "QA", "/a/b")
        self.assertEqual(argv, ["icode", "run", "p", "-a", "QA", "-C", "/a/b", "-q"])
        # 没 cwd：整对 -C 去掉
        argv = resolve_argv({"use": "command", "command": cmd}, "p", "", "")
        self.assertEqual(argv, ["icode", "run", "p", "-a", "Code", "-q"])

    def test_build_argv_without_prompt_placeholder(self):
        argv = build_argv(["echo"], "你好")
        self.assertEqual(argv, ["echo", "你好"])


class TestAgentEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        # 这里的用例在断言「提示词原样进到进程」，所以必须指到一个空 home：
        # 否则真人给自己挂的全局记忆 md 会追加在提示词后面，argv 就不止三行。
        self._old_home = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.dir)
        self.fake = self.dir / "fake_icode"
        self.fake.write_text(FAKE_ICODE, encoding="utf-8")
        self.fake.chmod(self.fake.stat().st_mode | stat.S_IEXEC)
        self.work = self.dir / "work"
        self.work.mkdir()

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old_home
        self.tmp.cleanup()

    def test_agent_and_cwd_reach_the_process(self):
        r = run_agent({"use": "icode", "binary": str(self.fake), "timeout": 20},
                      "看日志", cwd=str(self.work), agent_type="Explore",
                      job_id="")
        self.assertTrue(r.ok, f"假 iCode 应成功: {r.error}")
        got = (self.dir / "argv.txt").read_text(encoding="utf-8").split("\n")
        self.assertEqual(got[0], "run")
        self.assertEqual(got[1], "看日志")
        self.assertEqual(got[2:4], ["-a", "Explore"])
        self.assertEqual(got[4:6], ["-C", str(self.work)])
        self.assertEqual(got[6], "-q")

    def test_invalid_agent_type_falls_back_not_crash(self):
        """配置里写了不认识的角色，不能把整条命令拼坏。"""
        r = run_agent({"use": "icode", "binary": str(self.fake), "timeout": 20},
                      "p", cwd="", agent_type="胡说")
        self.assertTrue(r.ok)
        got = (self.dir / "argv.txt").read_text(encoding="utf-8").split("\n")
        self.assertEqual(got[2:4], ["-a", "Code"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
