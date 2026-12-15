"""通知里的可点链接：点开应该去哪、按钮文案、点了真的打开浏览器。"""

from __future__ import annotations

import argparse
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop.channels.desktop import hub_base, link_for  # noqa: E402
from autoloop.config import Config  # noqa: E402
from autoloop.notify_ask import _build_notice, open_url  # noqa: E402


def cfg(**hub):
    return Config(agents={}, notify=[], env={}, hub=hub)


class TestLink(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.pop("AGENT_AUTOLOOP_HUB_URL", None)

    def tearDown(self):
        if self._old is not None:
            os.environ["AGENT_AUTOLOOP_HUB_URL"] = self._old
        else:
            os.environ.pop("AGENT_AUTOLOOP_HUB_URL", None)

    def test_default_local_base(self):
        self.assertEqual(hub_base(cfg()), "http://127.0.0.1:4177")
        self.assertEqual(hub_base(cfg(port=4200)), "http://127.0.0.1:4200")

    def test_public_url_wins(self):
        """内网/手机点通知也得能打开，所以 publicUrl 优先于 127.0.0.1。"""
        c = cfg(port=4177, publicUrl="http://10.1.2.3:4177/")
        self.assertEqual(hub_base(c), "http://10.1.2.3:4177")
        self.assertEqual(link_for({"kind": "result", "job": "j1"}, c),
                         "http://10.1.2.3:4177/?job=j1")

    def test_env_overrides(self):
        os.environ["AGENT_AUTOLOOP_HUB_URL"] = "http://example.local:9000"
        self.assertEqual(hub_base(cfg(publicUrl="http://x")), "http://example.local:9000")

    def test_ask_goes_to_main_cards_page(self):
        n = {"kind": "ask", "card": {"id": "card_1", "title": "继续吗"}}
        self.assertEqual(link_for(n, cfg()), "http://127.0.0.1:4177/?card=card_1")

    def test_result_goes_to_that_job(self):
        n = {"kind": "result", "job": "job_9", "text": "做完了"}
        self.assertEqual(link_for(n, cfg()), "http://127.0.0.1:4177/?job=job_9")

    def test_reply_suffix_in_env_is_stripped(self):
        """hub 会把 AGENT_AUTOLOOP_HUB_URL 设成 .../reply；不能再拼成 /reply/?job="""
        os.environ["AGENT_AUTOLOOP_HUB_URL"] = "http://127.0.0.1:4300/reply"
        c = cfg()
        self.assertEqual(link_for({"kind": "result", "job": "j1"}, c),
                         "http://127.0.0.1:4300/?job=j1")
        self.assertEqual(link_for({"kind": "ask", "card": {"id": "c1"}}, c),
                         "http://127.0.0.1:4300/?card=c1")

    def test_public_url_with_reply_suffix(self):
        self.assertEqual(hub_base(cfg(publicUrl="http://10.0.0.5:4177/reply/")),
                         "http://10.0.0.5:4177")

    def test_wildcard_env_is_fixed_to_loopback(self):
        """老实例/外部脚本把 AGENT_AUTOLOOP_HUB_URL 写成 0.0.0.0，不能原样点出去。"""
        os.environ["AGENT_AUTOLOOP_HUB_URL"] = "http://0.0.0.0:4177/reply"
        c = cfg()
        self.assertEqual(hub_base(c), "http://127.0.0.1:4177")
        self.assertEqual(link_for({"kind": "ask", "card": {"id": "c9"}}, c),
                         "http://127.0.0.1:4177/?card=c9")

    def test_wildcard_public_url_is_fixed(self):
        c = cfg(port=4177, publicUrl="http://0.0.0.0:4177")
        self.assertEqual(hub_base(c), "http://127.0.0.1:4177")

    def test_no_context_goes_home(self):
        self.assertEqual(link_for({"kind": "notice", "text": "x"}, cfg()),
                         "http://127.0.0.1:4177/")


class TestLinksInText(unittest.TestCase):
    """Agent 回复正文里常带链接，用户想点的是它，不是管理页。"""

    def test_picks_links_from_text(self):
        from autoloop.channels.desktop import links_in
        t = ("做完了，详情见 http://10.1.2.3:8080/logs，也看 "
             "https://wiki.example.com/a/b?x=1。重复 http://10.1.2.3:8080/logs")
        self.assertEqual(links_in(t), ["http://10.1.2.3:8080/logs",
                                       "https://wiki.example.com/a/b?x=1"])

    def test_strips_trailing_punct(self):
        from autoloop.channels.desktop import links_in
        self.assertEqual(links_in("见 http://x.com/a）和 (http://y.com/b)。"),
                         ["http://x.com/a", "http://y.com/b"])

    def test_limit_and_dedupe(self):
        from autoloop.channels.desktop import links_in
        t = " ".join(f"http://h{i}.com/p" for i in range(5))
        self.assertEqual(len(links_in(t, limit=2)), 2)
        self.assertEqual(links_in("http://a.com http://a.com"), ["http://a.com"])

    def test_no_link(self):
        from autoloop.channels.desktop import links_in
        self.assertEqual(links_in("今天的日志没问题，全部正常"), [])
        self.assertEqual(links_in(""), [])


class TestNoticeButtons(unittest.TestCase):
    def ns(self, **kw):
        base = dict(card="", title="t", text="正文", options="", label="",
                    url="http://h:1/x", kind="", links=[])
        base.update(kw)
        return argparse.Namespace(**base)

    def test_plain_notice_has_open_button(self):
        _, body, actions = _build_notice(self.ns())
        self.assertEqual(actions, ["open", "打开页面", "default", "打开页面"])
        self.assertIn("正文", body)

    def test_ask_button_label(self):
        _, _, actions = _build_notice(self.ns(card="c1", options="继续,暂停"))
        self.assertEqual(actions, ["opt0", "继续", "opt1", "暂停",
                                   "open", "打开待拍板", "default", "打开待拍板"])

    def test_reply_links_become_buttons(self):
        """正文明说「详情见 http://...」，就该有个按钮直接点开它。"""
        t = "做完了，详情见 http://10.1.2.3:8080/logs"
        from autoloop.channels.desktop import links_in
        _, _, actions = _build_notice(self.ns(text=t, links=links_in(t)))
        self.assertEqual(actions, ["u0", "打开 10.1.2.3:8080", "open", "打开页面", "default", "打开页面"])

    def test_ask_does_not_add_link_buttons(self):
        """要拍板时按钮位置留给选项，别塞链接把选项挤掉。"""
        _, _, actions = _build_notice(self.ns(card="c1", options="继续,暂停",
                                            text="看 http://x.com/a"))
        self.assertEqual(actions, ["opt0", "继续", "opt1", "暂停",
                                   "open", "打开待拍板", "default", "打开待拍板"])

    def test_too_many_options_only_open(self):
        _, _, actions = _build_notice(self.ns(card="c1", options="a,b,c,д"))
        self.assertEqual(actions, ["open", "打开待拍板", "default", "打开待拍板"])


class TestDefaultAction(unittest.TestCase):
    """有些桌面只发 D-Bus 的 default 动作，点了正文也要打开链接。"""

    def test_default_opens_url(self):
        from unittest.mock import patch
        import autoloop.notify_ask as na
        with tempfile.TemporaryDirectory() as home:
            old = os.environ.get("AGENT_AUTOLOOP_HOME")
            os.environ["AGENT_AUTOLOOP_HOME"] = home
            try:
                args = argparse.Namespace(card="", links=[], url="http://h/x")
                with patch("autoloop.notify_ask.open_url", return_value=True) as opened:
                    na.run_action("default", args)
                    opened.assert_called_once_with("http://h/x")
            finally:
                if old is None:
                    os.environ.pop("AGENT_AUTOLOOP_HOME", None)
                else:
                    os.environ["AGENT_AUTOLOOP_HOME"] = old


class TestFallbackBody(unittest.TestCase):
    """没装 D-Bus 库（或 dbus 连不上）时退到 notify-send，链接只能写在正文里。"""

    def test_notify_send_body_contains_link(self):
        from autoloop.channels import desktop as d
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "args.txt"
            fake = Path(tmp) / "notify-send"
            fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{out}"\n', encoding="utf-8")
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            old_path = os.environ.get("PATH", "")
            os.environ.update({"PATH": tmp + os.pathsep + old_path, "DISPLAY": ":0"})
            # 不要靠改 _DBUS_CACHE 来“假装没有 D-Bus”：那条缓存带时间戳，
            # 只置 ok=False 并不生效（_dbus_ok 会按 TTL 重新探测）。麒麟这类
            # 自带 python3-dbus 的机器上，一旦探到有库就会去真发通知、返回成功，
            # 假 notify-send 永远不会被调用，测试就红。直接打桩，环境无关。
            from unittest.mock import patch
            try:
                with patch.object(d, "_dbus_ok", return_value=False), \
                        patch.object(d, "_try_dbus_notify", return_value=False):
                    ch = d.Channel({"type": "desktop"}, cfg())
                    ch.send({"kind": "result", "job": "job_x", "rule": "demo",
                             "text": "今天的日志没问题"})
                text = out.read_text(encoding="utf-8")
                self.assertIn("今天的日志没问题", text)
                self.assertIn("http://127.0.0.1:4177/?job=job_x", text,
                              "降级通知正文里没有链接，用户就没法点了")
            finally:
                os.environ["PATH"] = old_path
                os.environ.pop("DISPLAY", None)


class TestOpenBrowserFallbacks(unittest.TestCase):
    """点了没反应时最常见的两个原因：没有 xdg-open、以及没有任何命令能兜底。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self._old_home = os.environ.get("AGENT_AUTOLOOP_HOME")
        self._old_path = os.environ.get("PATH", "")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old_home
        os.environ["PATH"] = self._old_path
        self._tmp.cleanup()

    def _fake(self, tmp, name, out):
        f = Path(tmp) / name
        f.write_text(f'#!/bin/sh\necho "$@" >> "{out}"\n', encoding="utf-8")
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
        return f

    def test_falls_back_to_gio_without_xdg_open(self):
        bin_dir = Path(self._tmp.name) / "bin"
        bin_dir.mkdir()
        out = Path(self._tmp.name) / "called.txt"
        self._fake(bin_dir, "gio", out)
        os.environ["PATH"] = str(bin_dir)          # 只有 gio，没有 xdg-open
        from autoloop.notify_ask import open_url
        self.assertTrue(open_url("http://10.1.2.3:8080/logs"))
        import time
        for _ in range(20):
            if out.exists() and out.read_text().strip():
                break
            time.sleep(0.05)
        self.assertIn("open http://10.1.2.3:8080/logs", out.read_text())
        self.assertIn("用 gio", (log_path_text(self.home)), "走了兜底也要留痕")

    def test_xdg_open_error_falls_through(self):
        """xdg-open 报 "Unable to detect browser" 时不能当成功，要继续试下一个。"""
        bin_dir = Path(self._tmp.name) / "bin"
        bin_dir.mkdir()
        bad = bin_dir / "xdg-open"
        bad.write_text('#!/bin/sh\necho "Unable to detect browser" >&2\nexit 3\n',
                       encoding="utf-8")
        bad.chmod(bad.stat().st_mode | stat.S_IEXEC)
        out = Path(self._tmp.name) / "called.txt"
        self._fake(bin_dir, "gio", out)
        os.environ["PATH"] = str(bin_dir)
        from autoloop.notify_ask import open_url
        self.assertTrue(open_url("http://10.1.2.3:8080/logs"))
        text = log_path_text(self.home)
        self.assertIn("xdg-open 打开失败", text)
        self.assertIn("Unable to detect browser", text, "失败原因要记下来，否则查不出来")
        self.assertIn("用 gio", text)

    def test_webbrowser_last_resort(self):
        os.environ["PATH"] = str(Path(self._tmp.name))   # 一个浏览器命令都没有
        from unittest.mock import patch
        import autoloop.notify_ask as na
        with patch("webbrowser.open", return_value=True) as wb:
            self.assertTrue(na.open_url("http://x.com/a"))
            wb.assert_called_once_with("http://x.com/a")
        self.assertIn("webbrowser", log_path_text(self.home))

    def test_nothing_available_is_logged(self):
        os.environ["PATH"] = str(Path(self._tmp.name))
        from unittest.mock import patch
        import autoloop.notify_ask as na
        with patch("webbrowser.open", return_value=False):
            self.assertFalse(na.open_url("http://x.com/a"))
        text = log_path_text(self.home)
        self.assertIn("没有可用的浏览器打开命令", text)
        self.assertIn("http://x.com/a", text)


def log_path_text(home):
    f = Path(home) / "state" / "notify.log"
    return f.read_text(encoding="utf-8", errors="replace") if f.exists() else ""


class TestOpenBrowser(unittest.TestCase):
    def test_uses_xdg_open_when_present(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "called.txt"
            fake = Path(d) / "xdg-open"
            fake.write_text(f'#!/bin/sh\necho "$1" > "{out}"\n', encoding="utf-8")
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            old = os.environ.get("PATH", "")
            os.environ["PATH"] = d + os.pathsep + old
            try:
                self.assertTrue(open_url("http://127.0.0.1:4177/?job=j1"))
                import time
                for _ in range(20):
                    if out.exists() and out.read_text().strip():
                        break
                    time.sleep(0.05)
                self.assertEqual(out.read_text().strip(),
                                 "http://127.0.0.1:4177/?job=j1")
            finally:
                os.environ["PATH"] = old

    def test_no_browser_returns_false(self):
        with tempfile.TemporaryDirectory() as d:
            old = os.environ.get("PATH", "")
            os.environ["PATH"] = d          # 一个都没有
            try:
                self.assertFalse(open_url("http://x/"))
            finally:
                os.environ["PATH"] = old


if __name__ == "__main__":
    unittest.main(verbosity=2)
