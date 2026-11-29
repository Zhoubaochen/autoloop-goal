"""跨平台层的单元测试（Windows 分支靠 mock 验证，真机行为需在 Windows 上跑冒烟）。"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop import platform as plat                      # noqa: E402
from autoloop.channels import desktop                      # noqa: E402


class TestPidHelpers(unittest.TestCase):
    def test_alive_for_self(self):
        self.assertTrue(plat.pid_alive(os.getpid()))

    def test_not_alive_for_bogus_pid(self):
        self.assertFalse(plat.pid_alive(999999999))
        self.assertFalse(plat.pid_alive(0))
        self.assertFalse(plat.pid_alive("abc"))

    def test_start_time_is_epoch_seconds(self):
        got = plat.pid_start(os.getpid())
        self.assertIsNotNone(got)
        self.assertGreater(got, 1_500_000_000)      # 2017 年之后
        self.assertLess(got, 4_000_000_000)

    def test_cmdline_of_self_contains_python(self):
        cmd = plat.process_cmdline(os.getpid())
        self.assertIn("python", cmd.lower())

    def test_stop_refuses_foreign_process(self):
        ok, msg = plat.stop_pid(os.getpid(), must_contain="绝对不是我的命令xyz")
        self.assertFalse(ok, "命令行对不上时必须拒绝，否则会杀错进程")
        self.assertIn("不是我们的进程", msg)


class TestWindowsPid(unittest.TestCase):
    """Windows 上 os.kill 是「杀进程」，绝不能用来探测 —— 这里锁定走 OpenProcess。"""

    def test_windows_branch_does_not_call_os_kill(self):
        with patch.object(plat, "IS_WINDOWS", True), \
             patch("os.kill") as killed, \
             patch.object(plat, "_win_pid_alive", return_value=True):
            self.assertTrue(plat.pid_alive(4242))
            killed.assert_not_called()

    def test_windows_without_ctypes_says_dead(self):
        with patch.object(plat, "IS_WINDOWS", True):
            # Linux 上 ctypes 没有 windll，取不到句柄就当进程不存在（不能崩）
            self.assertFalse(plat.pid_alive(4242))


class TestDecode(unittest.TestCase):
    def test_utf8(self):
        self.assertEqual(plat.decode("中文输出".encode("utf-8")), "中文输出")

    def test_gbk_fallback(self):
        self.assertEqual(plat.decode("中文输出".encode("gbk")), "中文输出")

    def test_broken_bytes_never_raise(self):
        got = plat.decode(b"\xff\xfe\x00abc")
        self.assertIsInstance(got, str)
        self.assertIn("abc", got, "坏字节要被替换，不能整段丢掉")

    def test_none_and_str(self):
        self.assertEqual(plat.decode(None), "")
        self.assertEqual(plat.decode("直接是字符串"), "直接是字符串")


class TestWindowsNotify(unittest.TestCase):
    def test_not_windows_returns_false(self):
        if plat.IS_WINDOWS:
            self.skipTest("本机就是 Windows")
        with patch.object(plat, "IS_WINDOWS", False), \
             patch.dict(os.environ, {"AGENT_AUTOLOOP_FAKE_WINDOWS": ""}, clear=False):
            self.assertFalse(plat.win_notify("t", "b", "http://x"))

    def test_script_uses_bom_and_env(self):
        """中文标题经 PowerShell 时必须是带 BOM 的 UTF-8，否则 PowerShell 5 会乱码。"""
        src = plat._WIN_NOTIFY_PS1
        self.assertIn("$env:AL_TITLE", src)
        self.assertIn("BalloonTipClicked", src, "点气泡要能打开链接")
        self.assertIn("Start-Process $env:AL_URL", src)
        self.assertIn("utf-8-sig", Path(plat.__file__).read_text(encoding="utf-8"))


class TestDesktopWindowsChannel(unittest.TestCase):
    def _notice(self, **kw):
        base = {"kind": "result", "text": "发现 3 个异常", "rule": "demo", "job": "job-1"}
        base.update(kw)
        return base

    def test_windows_notify_gets_link_and_body(self):
        sent = {}

        def fake_notify(title, body, url="", wait=30):
            sent.update(title=title, body=body, url=url)
            return True

        with patch.object(plat, "IS_WINDOWS", True), \
             patch.object(plat, "win_notify", side_effect=fake_notify), \
             patch.dict(os.environ, {"AGENT_AUTOLOOP_HUB_URL": "http://10.1.2.3:8080"}, clear=False):
            desktop.Channel({}, None).send(self._notice())
        self.assertEqual(sent["title"], "任务结果 · demo")
        self.assertIn("发现 3 个异常", sent["body"])
        self.assertEqual(sent["url"], "http://10.1.2.3:8080/?job=job-1")

    def test_windows_ask_links_to_main_cards_page(self):
        sent = {}
        with patch.object(plat, "IS_WINDOWS", True), \
             patch.object(plat, "win_notify",
                          side_effect=lambda t, b, url="", wait=30:
                          sent.update(url=url) or True), \
             patch.dict(os.environ, {"AGENT_AUTOLOOP_HUB_URL": "http://10.1.2.3:8080/reply"},
                        clear=False):
            desktop.Channel({}, None).send({
                "kind": "ask", "rule": "demo", "job": "job-2",
                "card": {"id": "c1", "title": "要继续吗?", "text": "x", "options": ["继续", "暂停"]},
            })
        self.assertTrue(sent["url"].startswith("http://10.1.2.3:8080/?card="),
                        "Windows 气泡只能点整条，必须指向主管理页的待拍板")

    def test_notify_link_off_means_no_url(self):
        sent = {}

        class Cfg:
            notify_link = False

        with patch.object(plat, "IS_WINDOWS", True), \
             patch.object(plat, "win_notify",
                          side_effect=lambda t, b, url="", wait=30:
                          sent.update(url=url) or True):
            desktop.Channel({}, Cfg()).send(self._notice())
        self.assertEqual(sent["url"], "")


if __name__ == "__main__":
    unittest.main()
