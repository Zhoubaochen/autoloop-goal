"""D-Bus 通知器（独立子进程）：让桌面通知带按钮，点了直接回复或打开浏览器看页面。

独立运行的意义：hub 主进程保持零第三方依赖；只有本子进程需要 D-Bus 客户端库。

依赖（二选一，装哪个都行，自动探测）：
  - dbus-next（推荐）：pip install dbus-next，纯 Python、零依赖、免编译
  - python3-dbus：sudo apt install python3-dbus python3-gi（麒麟系统源）

调用：
  python3 -m autoloop.notify_ask --card <卡片id> --title "..." --text "..." \
      --options "继续,暂停" --url http://127.0.0.1:4177/

按钮规则：
  - ask 且选项 <= 2：每个选项一个按钮（点了直接 agent-autoloop answer <card> <序号>）+「打开待拍板」
  - ask 且选项 > 2 ：只放「打开待拍板」（网页里全部选项可点）
  - 普通通知（任务结果/告知）：只放「打开页面」（打开管理页里那条任务）
  - 打开动作依次尝试 xdg-open / gio open / sensible-browser（麒麟上一般都有 xdg-open）

退出码：0 = 已发通知（点击/关闭/超时后退出）；2 = 无 D-Bus 客户端库（调用方据此降级）；
        3 = D-Bus 连接/发送失败（无 session bus，如 SSH 无桌面）。
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # 项目根（autoloop/ 的上级）
HINT_PIP = "装依赖: pip install dbus-next（纯 Python 零依赖）"
HINT_APT = "或 apt: sudo apt install python3-dbus python3-gi"
NOTIFY_IFACE = "org.freedesktop.Notifications"
NOTIFY_PATH = "/org/freedesktop/Notifications"


LOG_MAX = 512 * 1024


def log_path() -> Path:
    home = Path(os.environ.get("AGENT_AUTOLOOP_HOME") or Path.home() / ".agent-autoloop")
    return home / "state" / "notify.log"


def _log(msg: str):
    """点按钮之后到底发生了什么，必须能查——不然「点了没反应」就只能靠猜。"""
    try:
        from datetime import datetime
        p = log_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() and p.stat().st_size > LOG_MAX:
            p.write_text(p.read_text(encoding="utf-8", errors="replace")[-LOG_MAX // 2:],
                         encoding="utf-8")
        with p.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


def build_answer_cmd() -> list[str]:
    """优先 PATH 里的 agent-autoloop，否则回退 python3 -m autoloop。"""
    exe = shutil.which("agent-autoloop")
    if exe:
        return [exe]
    return [sys.executable, "-m", "autoloop"]


def open_url(url: str) -> bool:
    """用系统默认浏览器打开链接。

    麒麟桌面一般有 xdg-open；没有就依次退到 gio / sensible-browser / x-www-browser /
    常见浏览器可执行文件；全都没有再用 Python 的 webbrowser 兜底。
    每次尝试都写 notify.log，点了没反应时能查出卡在哪一步。
    """
    tried = []
    # xdg-open / gio / x-www-browser 是「转交型」命令，会立刻返回，能查返回码；
    # 直接调浏览器会阻塞到自己退出，所以那几种只要启动成功就当成功。
    immediate = {"xdg-open", "gio", "sensible-browser", "x-www-browser"}
    for opener in (["xdg-open", url], ["gio", "open", url],
                   ["sensible-browser", url], ["x-www-browser", url],
                   ["firefox", url], ["chromium", url], ["google-chrome", url],
                   ["chromium-browser", url]):
        exe = opener[0]
        if not shutil.which(exe):
            continue
        tried.append(exe)
        try:
            if exe in immediate:
                # 关键：xdg-open 在缺桌面变量时会直接报 "Unable to detect browser"
                # 却返回非 0；以前 Popen 不看返回码，就成了「点了没反应」。
                r = subprocess.run(opener, capture_output=True, timeout=8)
                if r.returncode == 0:
                    _log(f"打开 {url} 用 {exe}")
                    print(f"OPEN: {url} via {exe}", flush=True)
                    return True
                err = (r.stderr or b"").decode("utf-8", errors="replace").strip()[:200]
                _log(f"用 {exe} 打开失败 rc={r.returncode} {err}")
                print(f"OPEN 失败 {exe} rc={r.returncode}: {err}",
                      file=sys.stderr, flush=True)
                continue
            subprocess.Popen(opener, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _log(f"打开 {url} 用 {exe}")
            print(f"OPEN: {url} via {exe}", flush=True)
            return True
        except subprocess.TimeoutExpired:
            _log(f"用 {exe} 打开超时（按已启动处理）")
            return True
        except Exception as e:          # 换下一个
            _log(f"用 {exe} 打开失败：{e}")
            print(f"OPEN 失败 {exe}: {e}", file=sys.stderr, flush=True)
    tried.append("webbrowser")
    try:
        import webbrowser
        if webbrowser.open(url):
            _log(f"打开 {url} 用 webbrowser 兜底")
            print(f"OPEN: {url} via webbrowser", flush=True)
            return True
        _log(f"webbrowser.open 返回失败：{url}")
    except Exception as e:
        _log(f"webbrowser 兜底失败：{e}")
    _log(f"没有可用的浏览器打开命令（试过 {', '.join(tried) or '无'}），链接：{url}")
    print(f"没有可用的浏览器打开命令（试过 {', '.join(tried)}）：{url}",
          file=sys.stderr)
    return False


def _label_for_link(url: str) -> str:
    """按钮文案：带上域名，一眼知道点开是哪个系统的页面，且不会长到显示不下。"""
    try:
        from urllib.parse import urlparse
        host = urlparse(url).netloc or url
    except Exception:
        host = url
    return ("打开 " + host)[:40]


def _manual_open_hint(url: str):
    """浏览器命令全部失败时，再发一条纯文本通知，别让用户以为按钮是坏的。"""
    exe = shutil.which("notify-send")
    if not exe:
        return
    try:
        subprocess.run([exe, "请手动打开这个链接", url],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=5)
    except Exception:
        pass


def run_action(key: str, args: argparse.Namespace):
    _log(f"点了按钮 action={key}")
    # "default" 是 D-Bus 通知规范里的「点通知正文」动作：有些桌面只把这个
    # 动作发过来，不认我们自己加的 open 按钮。以前没接这个 key，点了正文
    # 就只会关通知，看起来像没反应。
    if key in ("open", "default"):
        if not open_url(args.url):
            _manual_open_hint(args.url)
    elif key.startswith("u") and key[1:].isdigit():
        idx = int(key[1:])
        links = list(getattr(args, "links", []) or [])
        if 0 <= idx < len(links):
            open_url(links[idx])
    elif key.startswith("opt"):
        idx = key[3:]
        try:
            int(idx)
        except ValueError:
            return
        subprocess.Popen(build_answer_cmd() + ["answer", args.card, idx],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _build_notice(args: argparse.Namespace) -> tuple[str, str, list[str]]:
    options = [o for o in (args.options or "").split(",") if o.strip()]
    links = list(getattr(args, "links", []) or [])[:2]
    label = args.label or ("打开待拍板" if args.card else "打开页面")
    actions: list[str] = []
    if len(options) <= 2:
        for i, o in enumerate(options):
            actions += [f"opt{i}", o.strip()]
    # 回复正文里带的链接优先做成按钮：用户真正想点的是它，管理页放最后
    if links and not args.card:
        for i, u in enumerate(links):
            actions += [f"u{i}", _label_for_link(u)]
    actions += ["open", label]
    # 再补一个 D-Bus 规范里的默认动作：点通知正文（不是点按钮）也会打开页面。
    # 麒麟等桌面有时只把正文点击发成 default，不认 open 按钮；少这一段就会
    # 「通知直接关了、浏览器没开」。
    actions += ["default", label]

    body = (args.text or "").strip()
    if options and len(options) <= 2:
        body += f"\n（点按钮直接回复，或{label}）"
    elif body:
        body += f"\n{label}: {args.url}"
    return args.title, body, actions


# ---------------- 后端 1：dbus-next（推荐，纯 Python） ----------------
def run_dbus_next(args: argparse.Namespace) -> int:
    import asyncio
    from dbus_next import Message, MessageType
    from dbus_next.aio import MessageBus

    title, body, actions = _build_notice(args)
    notify_msg = Message(
        destination=NOTIFY_IFACE, path=NOTIFY_PATH, interface=NOTIFY_IFACE,
        member="Notify", signature="susssasa{sv}i",
        # expire_timeout=0：不让通知 60 秒就自己消失（用户可能过几分钟才点）
        body=["agent-autoloop", 0, "dialog-question", title, body, actions, {}, 0],
    )

    async def main():
        try:
            bus = await MessageBus().connect()
        except Exception as e:
            print(f"D-Bus 连接失败（SSH/无桌面会话总线?）: {e}", file=sys.stderr)
            return 3
        # 低层 add_message_handler 不会自动订阅广播信号，dbus-daemon 只给
        # AddMatch 过的连接转发信号——必须手动订阅两个需要的信号。
        for member in ("ActionInvoked", "NotificationClosed"):
            bus._add_match_rule(
                f"interface='{NOTIFY_IFACE}',path='{NOTIFY_PATH}',member='{member}'")
        done = asyncio.get_running_loop().create_future()
        loop = asyncio.get_running_loop()
        nid_box = {"nid": None}
        closing = {"scheduled": False}

        def finish():
            if not done.done():
                done.set_result(True)

        def handler(msg):
            if msg.message_type != MessageType.SIGNAL:
                return
            if msg.path != NOTIFY_PATH or msg.interface != NOTIFY_IFACE:
                return
            nid = nid_box["nid"]
            if nid is None:
                return
            if msg.member == "ActionInvoked" and msg.body and msg.body[0] == nid:
                run_action(str(msg.body[1]), args)
                if not done.done():
                    done.set_result(True)
            elif msg.member == "NotificationClosed" and msg.body and msg.body[0] == nid:
                # 有些桌面会先发 NotificationClosed、再发 ActionInvoked。
                # 以前这里立刻退出，动作就丢了——通知关了、浏览器没开。
                # 留一个很短的宽限期，让后到的点击动作还能被处理。
                if not closing["scheduled"]:
                    closing["scheduled"] = True
                    loop.call_later(0.6, finish)

        # 先挂 handler 再发 Notify：避免通知刚出现就被点、信号比 handler 先到。
        bus.add_message_handler(handler)
        try:
            reply = await bus.call(notify_msg)
        except Exception as e:
            print(f"D-Bus 通知发送失败: {e}", file=sys.stderr)
            return 3
        if reply.message_type == MessageType.ERROR:
            print(f"通知服务拒绝: {reply.error_name} {reply.body}", file=sys.stderr)
            return 3
        nid_box["nid"] = reply.body[0]
        try:
            # 等点击：默认 10 分钟，别 60 秒就撤（通知还在、点了却没人接）
            await asyncio.wait_for(done, timeout=args.wait if args.wait > 0 else None)
        except asyncio.TimeoutError:
            pass
        return 0

    return asyncio.run(main())


# ---------------- 后端 2：python3-dbus（apt 备选） ----------------
def run_dbus_python(args: argparse.Namespace) -> int:
    import dbus  # noqa: F401
    from dbus.mainloop.glib import DBusGMainLoop
    from gi.repository import GLib

    title, body, actions = _build_notice(args)
    mainloop = GLib.MainLoop()
    nid_box = {"nid": None}
    quit_once = {"done": False}

    def quit_main():
        if quit_once["done"]:
            return False
        quit_once["done"] = True
        try:
            mainloop.quit()
        except Exception:
            pass
        return False

    def on_action(n, key):
        nid = nid_box["nid"]
        if nid is None or int(n) != int(nid):
            return
        run_action(str(key), args)
        quit_main()

    def on_closed(n, _reason):
        nid = nid_box["nid"]
        if nid is None or int(n) != int(nid):
            return
        # 和 dbus-next 一样留宽限期：别在 ActionInvoked 前面就把进程退掉。
        GLib.timeout_add(600, quit_main)

    try:
        DBusGMainLoop(set_as_default=True)
        bus = dbus.SessionBus()
        # 先注册信号接收，再发 Notify，避免按钮点得早、信号先到。
        bus.add_signal_receiver(on_action, signal_name="ActionInvoked",
                                dbus_interface=NOTIFY_IFACE)
        bus.add_signal_receiver(on_closed, signal_name="NotificationClosed",
                                dbus_interface=NOTIFY_IFACE)
        obj = bus.get_object(NOTIFY_IFACE, NOTIFY_PATH)
        iface = dbus.Interface(obj, NOTIFY_IFACE)
        nid = iface.Notify("agent-autoloop", 0, "dialog-question",
                           title, body, actions, {}, 0)
        nid_box["nid"] = nid
    except Exception as e:
        print(f"D-Bus 通知失败: {e}", file=sys.stderr)
        return 3

    if args.wait > 0:      # 等太久就自己退，别无限挂着
        GLib.timeout_add_seconds(args.wait, quit_main)
    mainloop.run()
    return 0


def main() -> int:
    import os as _os
    if _os.name == "nt":
        # Windows 没有 D-Bus：用 PowerShell 气泡，点气泡直接打开链接
        from autoloop import platform as plat
        return 0 if plat.win_notify("Agent 通知", "", "") else 2
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--card", default="")     # 普通通知（任务结果等）没有卡片
    ap.add_argument("--label", default="")    # 按钮文案，默认按有无卡片自动定
    ap.add_argument("--title", default="Agent 问你一个问题")
    ap.add_argument("--text", default="")
    ap.add_argument("--options", default="")
    ap.add_argument("--url", default="http://127.0.0.1:4177/")
    ap.add_argument("--kind", default="")
    ap.add_argument("--wait", type=int, default=600,
                    help="等用户点按钮的秒数，0 = 一直等（默认 600）")
    ap.add_argument("--link", action="append", default=[], dest="links",
                    help="正文里的链接，做成可直接点的按钮（可多次传）")
    args = ap.parse_args()

    try:
        import dbus_next  # noqa: F401
        return run_dbus_next(args)
    except ImportError:
        pass
    try:
        import dbus  # noqa: F401
        return run_dbus_python(args)
    except ImportError as e:
        print(f"缺少 D-Bus 客户端库: {e}\n{HINT_PIP}\n{HINT_APT}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
