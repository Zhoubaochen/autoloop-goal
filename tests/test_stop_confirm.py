"""停止后必须确认进程组真的退出。

以前取消只发信号就写“已停止”，子进程/孙进程可能还在跑。这里钉住：
1. 普通进程 SIGTERM 后退出，返回 confirmed=True；
2. 忽略 SIGTERM 的进程被 SIGKILL，仍要确认组内无进程；
3. 带子进程的进程组被整组终止，不能只杀组长；
4. `_popen_run` 被取消时，异常对象带上 confirmed/detail/pgid，
   未确认时调用方可以据此不写“已停止”。
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop.agent import AgentCancelled, _group_alive, _popen_run, _terminate  # noqa: E402
from autoloop.platform import group_alive, pid_start, terminate_group  # noqa: E402

PY = sys.executable
STUBBORN = [PY, "-c", "import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);"
           "print('ready',flush=True);time.sleep(30)"]
QUICK = [PY, "-c", "print('ready',flush=True);time.sleep(30)"]
TREE = [PY, "-c", "import os,time;"
        "os.system('sleep 30 &');"
        "print('ready',flush=True);time.sleep(30)"]


class StopConfirmTest(unittest.TestCase):
    def _spawn(self, argv):
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True,
                                start_new_session=True)
        # 等它把 ready 打出来，确保真的跑起来了
        line = proc.stdout.readline()
        self.assertIn("ready", line or "")
        return proc

    def test_quick_process_confirmed(self):
        proc = self._spawn(QUICK)
        ok, detail = _terminate(proc, grace=0.5)
        self.assertTrue(ok, detail)
        self.assertIsNotNone(proc.poll())
        self.assertFalse(_group_alive(proc.pid), "进程组还有残留")

    def test_ignores_sigterm_still_confirmed(self):
        proc = self._spawn(STUBBORN)
        t0 = time.time()
        ok, detail = _terminate(proc, grace=0.5)
        self.assertTrue(ok, detail)
        self.assertLess(time.time() - t0, 4.0, "强杀后仍没确认退出")
        self.assertIsNotNone(proc.poll())
        self.assertFalse(_group_alive(proc.pid))

    def test_child_in_group_is_killed(self):
        proc = self._spawn(TREE)
        pgid = os.getpgid(proc.pid)
        ok, detail = _terminate(proc, grace=0.5)
        self.assertTrue(ok, detail)
        self.assertFalse(group_alive(pgid), f"组 {pgid} 里还有子进程")

    def test_cancel_raises_with_evidence(self):
        cancel = threading.Event()
        seen = {}

        def trip():
            time.sleep(0.3)
            cancel.set()

        def on_process(pid, pgid):
            seen["pid"], seen["pgid"] = pid, pgid

        threading.Thread(target=trip, daemon=True).start()
        with self.assertRaises(AgentCancelled) as ctx:
            _popen_run(STUBBORN, None, dict(os.environ), 30, cancel=cancel,
                       job_id="t-stop", on_process=on_process)
        e = ctx.exception
        self.assertTrue(e.confirmed, e.detail)
        self.assertIn("已确认进程退出", str(e))
        self.assertGreater(e.pgid, 0)
        self.assertFalse(group_alive(seen["pgid"]))

    def test_reused_pid_is_never_signalled(self):
        """启动时刻对不上（PID 已被复用）时，一个信号都不能发。"""
        proc = self._spawn(QUICK)
        started = int(pid_start(proc.pid) or 0)
        self.assertTrue(started)
        with mock.patch("autoloop.agent.pid_start", return_value=started + 1000):
            ok, detail = _terminate(proc, grace=0.2, pid_started=started)
        self.assertFalse(ok)
        self.assertIn("已被复用", detail)
        self.assertIsNone(proc.poll(), "不该给复用后的 PID 发信号")
        proc.kill()
        proc.wait(timeout=3)

    def test_unconfirmed_is_not_reported_as_stopped(self):
        """进程组始终被判定为“还活着”时，不能返回成功。"""
        proc = self._spawn(QUICK)
        with mock.patch("autoloop.agent._group_alive", return_value=True):
            ok, detail = _terminate(proc, grace=0.2)
        self.assertFalse(ok)
        self.assertIn("进程组", detail)
        proc.wait(timeout=3)

    def test_platform_terminate_group_confirms(self):
        proc = self._spawn(QUICK)
        pgid = os.getpgid(proc.pid)
        self.assertTrue(terminate_group(proc.pid, pgid, grace=0.5))
        self.assertFalse(group_alive(pgid))
        proc.wait(timeout=3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
