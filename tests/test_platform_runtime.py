"""platform.py 的本机真实行为：进程存活/启动时刻/命令行/进程组/端口/打开文件/通知/解码。

这个模块一半代码是「系统调用包装」，mock 掉就等于什么都没测；
所以除了真的会弹窗/开浏览器的那两处（用 monkeypatch 拦住），
其余都是真起子进程、真读 netstat / tasklist / CIM。
"""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from autoloop import platform as P


def spawn(code="import time; time.sleep(60)", env=None):
    return subprocess.Popen([sys.executable, "-c", code], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


class ProcessBasicsTest(unittest.TestCase):
    def test_pid_alive_inputs(self):
        self.assertTrue(P.pid_alive(os.getpid()))
        self.assertFalse(P.pid_alive("abc"))
        self.assertFalse(P.pid_alive(0))
        self.assertFalse(P.pid_alive(-5))
        self.assertFalse(P.pid_alive(99999999))

    def test_spawned_child_lifecycle(self):
        proc = spawn()
        try:
            self.assertTrue(P.pid_alive(proc.pid))
            started = P.pid_start(proc.pid)
            if P.IS_WINDOWS:
                self.assertIsInstance(started, int)
            cmd = ""
            for _ in range(5):                  # Get-CimInstance 偶尔慢一拍
                cmd = P.process_cmdline(proc.pid)
                if cmd:
                    break
                time.sleep(0.5)
            self.assertIn("python", cmd.lower())
            members = P.process_group(0, proc.pid)
            self.assertTrue(members)
            self.assertEqual(members[0]["pid"], str(proc.pid))
        finally:
            proc.kill()
            proc.wait(timeout=5)
        time.sleep(0.3)
        self.assertFalse(P.pid_alive(proc.pid))

    def test_pid_start_bad_inputs(self):
        self.assertIsNone(P.pid_start("abc"))
        self.assertIsNone(P.pid_start(99999999))

    def test_process_cmdline_unknown_pid(self):
        self.assertEqual(P.process_cmdline("abc"), "")
        self.assertEqual(P.process_cmdline(99999999), "")

    def test_process_group_inputs(self):
        self.assertEqual(P.process_group(0, 0), [])
        self.assertEqual(P.process_group("x", "y"), [])
        self.assertEqual(P.process_group(0, 99999999), [])

    def test_group_alive(self):
        self.assertFalse(P.group_alive("abc"))
        self.assertFalse(P.group_alive(0))
        if P.IS_WINDOWS:
            self.assertFalse(P.group_alive(os.getpid()))   # Windows 没有进程组

    def test_stop_pid_checks_cmdline(self):
        proc = spawn()
        try:
            ok, msg = P.stop_pid(proc.pid, must_contain="绝不可能出现的字符串")
            self.assertFalse(ok)
            self.assertIn("不是我们的进程", msg)
            ok, msg = P.stop_pid(proc.pid, must_contain="")
            self.assertTrue(ok, msg)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        self.assertFalse(P.pid_alive(proc.pid))
        # 已经退出的 pid：命令行取不到，直接拒绝
        ok, msg = P.stop_pid(99999999, must_contain="")
        self.assertFalse(ok)
        self.assertTrue(msg)

    def test_terminate_group(self):
        proc = spawn()
        try:
            self.assertTrue(P.terminate_group(proc.pid, grace=2.0))
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        self.assertFalse(P.terminate_group("abc"))
        self.assertFalse(P.terminate_group(0))
        # 启动时刻对不上 → 拒绝（防止 pid 复用误杀）
        self.assertFalse(P.terminate_group(os.getpid(), pid_started=1))


class PortTest(unittest.TestCase):
    def test_listen_pids_finds_our_socket(self):
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        try:
            pids = P.listen_pids(port)
            self.assertIn(os.getpid(), pids)
        finally:
            s.close()
        self.assertEqual(P.listen_pids("abc"), [])
        self.assertEqual(P.listen_pids(0), [])
        self.assertEqual(P.listen_pids(99999), [])
        self.assertEqual(P.listen_pids(1), P.listen_pids(1))     # 不抛异常即可


class OpenThingsTest(unittest.TestCase):
    def test_open_url_branches(self):
        self.assertFalse(P.open_url(""))
        with mock.patch.object(P.os, "startfile", create=True) as start:
            start.side_effect = OSError("没有浏览器")
            self.assertFalse(P.open_url("https://example.com"))
        with mock.patch.object(P.os, "startfile", create=True) as start:
            self.assertTrue(P.open_url("https://example.com"))
            start.assert_called_once()

    def test_open_path_branches(self):
        self.assertFalse(P.open_path(""))
        self.assertFalse(P.open_path(str(Path(tempfile.mkdtemp()) / "没有这个文件"))
                         if False else P.open_path("/不存在的路径/xyz"))
        tmp = Path(tempfile.mkdtemp()) / "a.txt"
        tmp.write_text("x", encoding="utf-8")
        with mock.patch.object(P.os, "startfile", create=True) as start:
            self.assertTrue(P.open_path(str(tmp)))
        with mock.patch.object(P.os, "startfile", create=True) as start:
            start.side_effect = OSError("打不开")
            self.assertFalse(P.open_path(str(tmp)))

    def test_win_notify(self):
        tmp = Path(tempfile.mkdtemp())
        with mock.patch.object(P, "IS_WINDOWS", False), \
                mock.patch.dict(os.environ, {"AGENT_AUTOLOOP_FAKE_WINDOWS": ""}):
            self.assertFalse(P.win_notify("标题", "正文"))
        with mock.patch.object(P.shutil, "which", return_value=None):
            self.assertFalse(P.win_notify("标题", "正文"))
        with mock.patch.object(P.shutil, "which", return_value="powershell"), \
                mock.patch.object(P.subprocess, "Popen") as popen:
            if P.IS_WINDOWS:
                self.assertTrue(P.win_notify("标题", "正文", "https://x", wait=1))
                argv = popen.call_args[0][0]
                self.assertIn("-File", argv)
                # 提示词脚本落盘，且带 BOM（PowerShell 5 才不乱码）
                script = Path(argv[argv.index("-File") + 1])
                self.assertTrue(script.is_file())
                self.assertTrue(script.read_bytes().startswith(b"\xef\xbb\xbf"))
            else:                       # 非 Windows 上不写脚本，直接 False
                self.assertFalse(P.win_notify("标题", "正文"))
        if P.IS_WINDOWS:
            with mock.patch.object(P.shutil, "which", return_value="powershell"), \
                    mock.patch.object(P.subprocess, "Popen") as popen:
                popen.side_effect = OSError("起不来")
                self.assertFalse(P.win_notify("标题", "正文"))


class DecodeTest(unittest.TestCase):
    def test_decode(self):
        self.assertEqual(P.decode(None), "")
        self.assertEqual(P.decode("已经是文本"), "已经是文本")
        self.assertEqual(P.decode("中文".encode("utf-8")), "中文")
        self.assertEqual(P.decode("中文".encode("gb18030")), "中文")
        self.assertEqual(P.decode(b"\xff\xfe\x00bad"), P.decode(b"\xff\xfe\x00bad"))
        self.assertTrue(P.decode(b"\xff\xfe\x00bad"))

    def test_default_shell(self):
        shell = P.default_shell()
        if P.IS_WINDOWS:
            self.assertTrue(shell[0].lower().endswith("cmd.exe"), shell)
            self.assertEqual(shell[1:], ["/c"])
        else:
            self.assertEqual(shell, ["/bin/sh", "-c"])

    def test_windows_helpers(self):
        if not P.IS_WINDOWS:
            self.skipTest("Windows 专用分支")
        self.assertTrue(P._win_pid_alive(os.getpid()))
        self.assertFalse(P._win_pid_alive(99999999))
        self.assertIsInstance(P._pid_start_windows(os.getpid()), int)
        self.assertIsNone(P._pid_start_windows(99999999))


class WinExeResolutionTest(unittest.TestCase):
    """PATH 里没有 System32 的环境（快捷方式 / 受限 shell）也要能找到外部命令。"""

    def test_win_exe_falls_back_to_system32(self):
        with mock.patch.object(P.shutil, "which", return_value=None):
            resolved = P._win_exe("tasklist")
        if P.IS_WINDOWS:
            self.assertTrue(Path(resolved).is_file(), resolved)
            self.assertIn("tasklist", resolved.lower())
        else:
            self.assertEqual(resolved, "tasklist")      # 非 Windows 原样返回

    def test_win_exe_unknown_command_keeps_name(self):
        with mock.patch.object(P.shutil, "which", return_value=None):
            self.assertEqual(P._win_exe("根本不存在的命令"), "根本不存在的命令")

    def test_win_argv_only_replaces_program(self):
        argv = ["taskkill", "/PID", "1234", "/F"]
        with mock.patch.object(P.shutil, "which", return_value=None):
            out = P._win_argv(argv)
        self.assertEqual(out[1:], argv[1:])
        self.assertTrue(out[0].lower().endswith("taskkill.exe") or out[0] == "taskkill")
        self.assertEqual(P._win_argv([]), [])

    def test_looks_like_image_name(self):
        self.assertTrue(P._looks_like_image_name("python.exe"))
        self.assertTrue(P._looks_like_image_name("  PYTHON.EXE "))
        self.assertFalse(P._looks_like_image_name("C:\\x\\python.exe -m autoloop up"))
        self.assertFalse(P._looks_like_image_name(""))
        self.assertFalse(P._looks_like_image_name("autoloop"))

    def test_windows_cmdline_chain_and_wmic_fallback(self):
        if not P.IS_WINDOWS:
            self.skipTest("Windows 专用分支")
        self.assertIn("python", P._windows_cmdline(os.getpid()).lower())
        # powershell 全挂 → 走 wmic 兜底
        real_run = subprocess.run

        def fake_run(argv, *a, **kw):
            if str(argv[0]).lower().endswith(("powershell.exe", "powershell", "pwsh", "pwsh.exe")):
                raise OSError("powershell 不在 PATH")
            return mock.Mock(returncode=0,
                             stdout=f"CommandLine=C:\\Python\\python.exe -m autoloop up\n")

        with mock.patch.object(subprocess, "run", side_effect=fake_run):
            self.assertIn("autoloop up", P._windows_cmdline(os.getpid()))
        self.assertIsNotNone(real_run)

    def test_stop_pid_degrades_to_image_name(self):
        """命令行取不到、只拿到 python.exe 时要放行；拿到别的进程名要拒绝。"""
        if not P.IS_WINDOWS:
            self.skipTest("Windows 专用分支")
        proc = spawn()
        try:
            with mock.patch.object(P, "process_cmdline", return_value="python.exe"):
                ok, msg = P.stop_pid(proc.pid, must_contain="autoloop")
            self.assertTrue(ok, msg)
            self.assertIn("按进程名", msg)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        proc2 = spawn()
        try:
            with mock.patch.object(P, "process_cmdline", return_value="notepad.exe"):
                ok, msg = P.stop_pid(proc2.pid, must_contain="autoloop")
            self.assertFalse(ok)
            self.assertIn("不是我们的进程", msg)
        finally:
            if proc2.poll() is None:
                proc2.kill()
            proc2.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
