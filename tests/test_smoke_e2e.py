"""把交付前的冒烟脚本接进 pytest：每条脚本都真起进程/真起 HTTP 服务。

这些脚本本来就在 `tests/run_all.sh` 里跑（unit + smoke 一起才算交付通过），
这里接进 pytest 是为了两件事：
1. 回归时 `pytest tests` 一条命令就能覆盖单元 + 冒烟，不会漏跑；
2. 子进程用 `coverage run --append`（数据文件走 COVERAGE_FILE 环境变量），
   CLI / hub / 文件监控这些只能在真进程里走到的代码也能进覆盖率统计。

只收录在 Windows 上实测能绿的脚本：`smoke_log`（要 /bin/sh 与退出码文案）、
`smoke_cron`（要 shell 命令）在 Windows 上本来就红，`smoke_notify*` 要 dbus，
留在 run_all.sh 的 Linux 流水线里跑。
"""
import os
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SMOKE = ["smoke_web.py", "smoke_hub.py", "smoke_cli.py", "smoke_skill.py",
         "smoke_filewatch.py", "smoke_icode.py"]


@unittest.skipUnless(SMOKE and (Path(__file__).parent / SMOKE[0]).is_file(),
                     "冒烟脚本不在")
class SmokeSuiteTest(unittest.TestCase):
    """一条用例跑一条冒烟脚本；失败时把脚本最后几十行贴出来。"""

    def run_smoke(self, name: str, timeout: int):
        script = Path(__file__).parent / name
        env = dict(os.environ)
        env["AGENT_AUTOLOOP_LOG"] = "warn"
        env["COVERAGE_FILE"] = str(REPO / ".coverage.smoke")
        argv = [sys.executable, "-m", "coverage", "run", "--append", str(script)]
        proc = subprocess.run(argv, cwd=str(REPO), env=env, timeout=timeout,
                              capture_output=True, text=True, errors="replace")
        if proc.returncode != 0:
            tail = "\n".join((proc.stdout or "").splitlines()[-40:])
            self.fail(f"{name} 冒烟失败（rc={proc.returncode}）：\n{tail}")
        return proc

    def test_web_smoke(self):
        self.run_smoke("smoke_web.py", timeout=180)

    def test_hub_smoke(self):
        self.run_smoke("smoke_hub.py", timeout=120)

    def test_skill_smoke(self):
        self.run_smoke("smoke_skill.py", timeout=120)

    def test_filewatch_smoke(self):
        self.run_smoke("smoke_filewatch.py", timeout=120)

    def test_icode_smoke(self):
        self.run_smoke("smoke_icode.py", timeout=120)

    def test_cli_smoke(self):
        # CLI 全流程要起服务再停服务，实测在本机约 90 秒，给足余量
        self.run_smoke("smoke_cli.py", timeout=300)


if __name__ == "__main__":
    unittest.main()
