"""桌面通知通道（麒麟/主流 Linux）。

- 有链接的通知（默认全部）：优先 D-Bus 通知器（autoloop/notify_ask.py），提醒里带
  「打开页面 / 打开待拍板」按钮，点了用默认浏览器打开对应页面：
    · 要拍板（ask）→ /?card=<卡片id>（和侧栏「待拍板」是同一个主管理页）
    · 任务结果/告知 → /?job=<任务id>（管理页里那条任务的详情）
  无 D-Bus 库 / 连不上总线时降级 notify-send，链接写进正文（纯文本通知没有按钮，只能复制）。
- 无桌面环境（SSH/纯终端）：降级记日志。
- 站点地址取值顺序：AGENT_AUTOLOOP_HUB_URL → config.hub.publicUrl → http://127.0.0.1:<port>
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from ..log import debug, error, info, warn

ROOT = Path(__file__).resolve().parent.parent.parent  # 项目根（autoloop/channels/ 的上上级）


def _title_for(notice: dict) -> str:
    if notice.get("kind") == "ask":
        return "Agent 问你一个问题"
    if notice.get("kind") == "result":
        rule = notice.get("rule") or ""
        return f"任务结果 · {rule}" if rule else "任务结果"
    if notice.get("kind") == "answer":
        rule = notice.get("rule") or ""
        return f"已收到你的选择 · {rule}" if rule else "已收到你的选择"
    return "Agent 通知"


def _body_for(notice: dict) -> str:
    card = notice.get("card")
    if card:
        lines = [card.get("title", "")]
        if card.get("text"):
            lines.append(card["text"])
        if card.get("options"):
            lines.append("选项: " + " / ".join(str(o) for o in card["options"]))
        lines.append("运行 agent-autoloop status 查看")
        return "\n".join(lines)
    return str(notice.get("text", ""))


_WILDCARD_HOSTS = {"0.0.0.0", "::", "[::]", "*", ""}


def host_is_wildcard(url: str) -> bool:
    """这个地址里的主机名是不是「通配绑定地址」（0.0.0.0 / :: 之类）。"""
    try:
        host = (urlsplit(str(url or "")).hostname or "").strip()
    except ValueError:
        return False
    return host in _WILDCARD_HOSTS


def fix_wildcard(url: str) -> str:
    """把 0.0.0.0 / :: 这类点不开的地址换成 127.0.0.1，别的原样返回。

    绑 0.0.0.0 只是「谁来连都行」，它不是一个能访问的地址：浏览器点不开，
    而且不是回环，点开还会被要求重新认证。旧实例/外部脚本留下的环境变量里
    常是这种值，所以在「拼链接」这一步再兜一次底，不只靠启动时改。
    """
    if not url or not host_is_wildcard(url):
        return url
    try:
        p = urlsplit(str(url))
    except ValueError:
        return url
    netloc = "127.0.0.1" + (f":{p.port}" if p.port else "")
    return urlunsplit((p.scheme or "http", netloc, p.path, p.query, p.fragment))


def _strip_reply(base: str) -> str:
    """`AGENT_AUTOLOOP_HUB_URL` 常被写成 .../reply（回复页），要拿站点根再拼别的页面。"""
    base = base.rstrip("/")
    return base[:-len("/reply")] if base.endswith("/reply") else base


def hub_base(config=None) -> str:
    """管理页地址：优先 publicUrl（手机/别的机器也能点开），其次本机默认端口。"""
    env = (os.environ.get("AGENT_AUTOLOOP_HUB_URL") or "").strip()
    if env:
        return fix_wildcard(_strip_reply(env))
    hub = {}
    if config is not None:
        hub = getattr(config, "hub", None) or {}
    base = str(hub.get("publicUrl") or hub.get("public_url") or "").strip()
    if base:
        return fix_wildcard(_strip_reply(base))
    try:
        port = int(hub.get("port") or 4177)
    except (TypeError, ValueError):
        port = 4177
    return f"http://127.0.0.1:{port}"


def link_for(notice: dict, config=None) -> str:
    """这条通知点开该去哪：要拍板 → 主管理页待拍板；任务结果/告知 → 执行记录里那条任务。

    不再指向独立的 /reply 简化页：那个页面和侧栏「待拍板」不是同一套 UI，
    用户从桌面通知点进来会觉得两边不一致。旧 /reply 仍然保留，旧链接继续可用。
    """
    base = hub_base(config)
    card = notice.get("card") or {}
    if card.get("id"):
        return f"{base}/?card={card['id']}"
    if notice.get("job"):
        return f"{base}/?job={notice['job']}"
    return base + "/"


_URL_RE = re.compile(r"https?://[^\s<>\"'）)】\]，。；;]+", re.I)


def links_in(text: str, limit: int = 2) -> list[str]:
    """从 Agent 回复/通知正文里挑出可以直接点的链接（去重、最多 limit 个）。

    正文里 agent 常写「详情见 http://内网/xxx」这种，用户想点这个，而不是管理页。
    """
    out: list[str] = []
    for m in _URL_RE.findall(str(text or "")):
        u = m.rstrip(".,;:!?）)】]》>")
        if u and u not in out:
            out.append(u)
        if len(out) >= limit:
            break
    return out


def _has_desktop() -> bool:
    from .. import platform as plat
    if plat.IS_WINDOWS:
        return True          # Windows 桌面基本都在（服务由用户会话启动时）
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


_DBUS_CACHE: dict = {}
_DBUS_TTL = 300      # 探测结果缓存 5 分钟（装完 dbus-next 不用重启 hub）


def _link_enabled(config=None) -> bool:
    return bool(getattr(config, "notify_link", True)) if config is not None else True


def _dbus_ok() -> bool:
    """快速探测本机是否有 D-Bus 客户端库（dbus-next 或 python3-dbus，子进程检查）。

    结果缓存在进程内：通知多的时候没必要每条都起子进程探一次。
    """
    now = time.monotonic()
    if _DBUS_CACHE.get("at", -1e9) + _DBUS_TTL > now:
        return bool(_DBUS_CACHE.get("ok"))
    _DBUS_CACHE["ok"] = _probe_dbus()
    _DBUS_CACHE["at"] = now
    return _DBUS_CACHE["ok"]


def _probe_dbus() -> bool:
    probe = (
        "import sys\n"
        "try:\n"
        "    import dbus_next\n"
        "    sys.exit(0)\n"
        "except ImportError:\n"
        "    pass\n"
        "try:\n"
        "    import dbus\n"
        "    sys.exit(0)\n"
        "except ImportError:\n"
        "    sys.exit(1)\n"
    )
    try:
        r = subprocess.run([sys.executable, "-c", probe],
                           capture_output=True, timeout=5)
        return r.returncode == 0
    except Exception as e:
        debug("desktop", "D-Bus 探测失败，按不可用处理（通知会降级）", error=str(e))
        return False


def _try_dbus_notify(notice: dict, url: str, config=None) -> bool:
    """用 D-Bus 通知器发带按钮的通知。

    可靠性：子进程 2 秒内退出 = 失败（缺库/连不上总线/无通知守护进程），
    返回 False 让调用方降级；还活着 = 通知已发出、在等用户点击，返回 True。
    """
    card = notice.get("card") or {}
    options = [str(o) for o in (card.get("options") or [])]
    if card:
        text = "\n".join(x for x in [card.get("title", ""), card.get("text", "")] if x)
    else:
        text = _body_for(notice)
    links = links_in(text if card else _body_for(notice))
    cmd = [sys.executable, "-m", "autoloop.notify_ask",
           "--card", str(card.get("id", "")),
           "--title", _title_for(notice),
           "--text", text,
           "--options", ",".join(options),
           "--url", url,
           "--kind", str(notice.get("kind") or ""),
           "--wait", "300"]        # 5 分钟等点击：太长会堆子进程，太短用户刚看到就失效
    for u in links:
        cmd += ["--link", u]
    try:
        proc = subprocess.Popen(cmd, cwd=str(ROOT),
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE,
                                # 别和 hub 绑在同一个进程组：hub 重启/停服务时
                                # 已经弹出来的通知仍能接住点击，不会「关了没反应」。
                                start_new_session=True)
    except Exception as e:
        warn("desktop", "D-Bus 通知器启动失败，降级 notify-send", error=str(e))
        return False
    try:
        proc.wait(timeout=2)  # 2 秒内退出 = 失败
        err = ""
        if proc.stderr:
            err = proc.stderr.read().decode("utf-8", errors="replace").strip()
        if err:
            warn("desktop", "D-Bus 通知器失败，降级 notify-send", error=err)
        return False
    except subprocess.TimeoutExpired:
        return True  # 存活 = 通知已发出，正在等点击


class Channel:
    def __init__(self, spec: dict, config=None):
        self.spec = spec or {}
        self.config = config

    def send(self, notice: dict):
        title = _title_for(notice)
        body = _body_for(notice)
        if not body:
            return
        if not _has_desktop():
            # 降级：无桌面 / SSH 终端（通知进 hub 日志）
            info("desktop", "无桌面环境，通知只记日志（DISPLAY 为空）",
                 title=title, body=body)
            return

        # Windows：PowerShell 气泡提示，点气泡/图标就直接打开链接
        from .. import platform as plat
        if plat.IS_WINDOWS:
            url = link_for(notice, self.config) if _link_enabled(self.config) else ""
            shown = body if not url else f"{body}\n\n{url}"
            if plat.win_notify(title, shown, url=url):
                return
            info("desktop", "Windows 气泡通知没发出去（PowerShell 不可用？），只记日志",
                 title=title, body=shown)
            return

        # 有链接就尽量给一个能点的按钮：任何通知都先试 D-Bus（不只是 ask）
        url = link_for(notice, self.config) if _link_enabled(self.config) else ""
        if url and _dbus_ok():
            if _try_dbus_notify(notice, url, self.config):
                return

        # 降级：notify-send（纯文本没有按钮，只能把链接写在正文里）
        if shutil.which("notify-send"):
            shown = body if not url else f"{body}\n\n{url}"
            r = subprocess.run(["notify-send", title, shown], check=False,
                               capture_output=True)
            if r.returncode != 0:
                err = r.stderr.decode("utf-8", errors="replace").strip()
                error("desktop", "notify-send 执行失败（桌面通知没弹的原因）", error=err)
            return
        info("desktop", "未安装 notify-send，通知只记日志", title=title, body=body)
