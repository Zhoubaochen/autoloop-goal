"""platform.py 的进程/端口/解码助手：只读真实状态，不杀任何进程。

这里的断言全部基于「自己这个进程」或「明显不存在的 pid/端口」，
所以可以在任何机器上跑，也不会误伤别人的进程。
"""

from __future__ import annotations

import os
import sys
import unittest

from autoloop import platform as plat


class PidAliveTest(unittest.TestCase):
    def test_own_pid_is_alive(self):
        self.assertTrue(plat.pid_alive(os.getpid()))

    def test_bad_pids_are_not_alive(self):
        for bad in (0, -1, -9999, "not-a-pid", None, 999999):
            self.assertFalse(plat.pid_alive(bad), f"{bad!r} 不该算活着")

    def test_pid_start_of_own_process(self):
        start = plat.pid_start(os.getpid())
        self.assertIsNotNone(start)

    def test_pid_start_of_missing_process(self):
        self.assertIsNone(plat.pid_start(999999))

    def test_process_cmdline_of_own_process(self):
        cmd = plat.process_cmdline(os.getpid())
        self.assertTrue(cmd)
        self.assertIn("python", cmd.lower())

    def test_process_cmdline_of_missing_process(self):
        self.assertEqual(plat.process_cmdline(999999), "")

    def test_group_alive_with_missing_group(self):
        self.assertFalse(plat.group_alive(999999))


class ListenPidsTest(unittest.TestCase):
    def test_invalid_ports_return_empty(self):
        for bad in (0, -1, 70000, "abc", None):
            self.assertEqual(plat.listen_pids(bad), [], f"{bad!r} 不该有监听进程")

    def test_free_port_returns_empty(self):
        # 65432 基本不会被占；真被占了也只是多一个 pid，不断言空
        self.assertIsInstance(plat.listen_pids(65432), list)

    def test_listen_pids_is_sorted_and_ints(self):
        pids = plat.listen_pids(4200)
        self.assertIsInstance(pids, list)
        self.assertEqual(pids, sorted(pids))
        self.assertTrue(all(isinstance(p, int) for p in pids))


class StopPidGuardTest(unittest.TestCase):
    def test_refuses_pid_whose_cmdline_does_not_match(self):
        ok, msg = plat.stop_pid(os.getpid(), must_contain="no-such-token-xyz")
        self.assertFalse(ok)
        self.assertIn("不是我们的进程", msg)

    def test_refuses_missing_pid(self):
        ok, msg = plat.stop_pid(999999, must_contain="")
        self.assertFalse(ok)
        self.assertTrue(msg)


class DecodeTest(unittest.TestCase):
    def test_none_and_str_pass_through(self):
        self.assertEqual(plat.decode(None), "")
        self.assertEqual(plat.decode("已经是字符串"), "已经是字符串")

    def test_utf8_bytes(self):
        self.assertEqual(plat.decode("中文".encode("utf-8")), "中文")

    def test_gbk_bytes_fall_back(self):
        raw = "中文".encode("gb18030")
        self.assertEqual(plat.decode(raw), "中文")

    def test_default_shell(self):
        shell = plat.default_shell()
        self.assertIsInstance(shell, list)
        self.assertEqual(len(shell), 2)
        if sys.platform == "win32":
            self.assertEqual(shell[0], "cmd.exe")
        else:
            self.assertEqual(shell[0], "/bin/sh")


if __name__ == "__main__":
    unittest.main()
