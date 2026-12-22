"""本地拍板监听器：在自己电脑上跑，只收你关注的那几个自动化任务。

用法（同事机器上也能跑，只要有 Python 3.8+，不装任何依赖）：

    python -m autoloop.watch_cli --url http://192.168.1.3:4200 --token <口令>

第一次运行会把自动化任务列出来让你勾（逗号分隔，回车=全部），选完存到
~/.autoloop-watch.json，以后直接跑同一条命令就沿用上次的选择。

    --list              只看有哪些任务可订，不入流
    --rules a,b         不改存档，临时只关注这几个任务
    --all               关注全部
    --dry-run           不弹系统通知，只在终端打印（验收事件流通没通时用）
    --notify-answer     别人拍完板也提醒一声（默认只提醒「等你拍板」）

设计上的两个取舍：
  - 只读事件流，拿的是和网页同一套口令，不做任何写操作。
  - 断线自己重连（退避到 30 秒），心跳 20 秒一次，超过 45 秒没动静就当假死重连。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

CONFIG = os.path.join(os.path.expanduser("~"), ".autoloop-watch.json")
READ_TIMEOUT = 45          # 服务端 20 秒一个心跳，留一倍余量
BACKOFF = [1, 2, 5, 10, 20, 30]


def load_conf() -> dict:
    try:
        with open(CONFIG, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_conf(conf: dict) -> None:
    try:
        with open(CONFIG, "w", encoding="utf-8") as fh:
            json.dump(conf, fh, ensure_ascii=False, indent=2)
        if os.name != "nt":
            os.chmod(CONFIG, 0o600)          # 里面存着口令
    except OSError as e:
        print("存配置失败（不影响这次运行）：%s" % e, file=sys.stderr)


def get(url: str, token: str, timeout: float = 15.0):
    req = urllib.request.Request(url)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    return urllib.request.urlopen(req, timeout=timeout)


def list_rules(url: str, token: str) -> list:
    with get(url.rstrip("/") + "/api/watch/rules", token) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("rules") or []


def ask_rules(rules: list) -> list:
    """让人勾选要关注的任务；非交互环境（管道/重定向）直接全选。"""
    print("可关注的自动化任务：")
    for i, r in enumerate(rules, 1):
        state = "启用" if r.get("enabled", True) else "停用"
        when = ("  " + r["when"]) if r.get("when") else ""
        print("  %2d) %-20s %-6s%s" % (i, r.get("name", ""), state, when))
    if not sys.stdin.isatty():
        print("（非交互环境，默认关注全部）")
        return [r.get("name") for r in rules]
    try:
        raw = input("输入要关注的编号，逗号分隔；直接回车=全部：").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return [r.get("name") for r in rules]
    if not raw:
        return [r.get("name") for r in rules]
    picked = []
    for part in raw.replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if part.isdigit() and 1 <= int(part) <= len(rules):
            picked.append(rules[int(part) - 1].get("name"))
        else:
            picked.append(part)              # 也允许直接写任务名
    return picked or [r.get("name") for r in rules]


def _ps_toast(title: str, text: str) -> bool:
    """Windows 10/11 系统通知。用 PowerShell 的 WinRT 接口，不装第三方模块。"""
    ps = r"""
$ErrorActionPreference='Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom, ContentType=WindowsRuntime] | Out-Null
$t=@'
<toast><visual><binding template="ToastText02">
<text id="1">__TITLE__</text><text id="2">__TEXT__</text>
</binding></visual></toast>
'@
$xml=New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml($t)
$toast=New-Object Windows.UI.Notifications.ToastNotification $xml
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('AutoLoop').Show($toast)
"""
    ps = ps.replace("__TITLE__", _xml(title)).replace("__TEXT__", _xml(text))
    exe = shutil.which("powershell") or shutil.which("pwsh")
    if not exe:
        return False
    try:
        p = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, timeout=15,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return p.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _xml(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def notify(title: str, text: str) -> None:
    """弹系统通知；哪个平台用哪个命令，失败就退回终端打印（不装作成功）。"""
    ok = False
    if sys.platform.startswith("win"):
        ok = _ps_toast(title, text)
        if not ok:
            try:
                import winsound
                winsound.MessageBeep()
            except Exception:
                pass
    elif sys.platform == "darwin":
        script = 'display notification "%s" with title "%s"' % (
            text.replace('"', "'"), title.replace('"', "'"))
        ok = subprocess.call(["osascript", "-e", script]) == 0
    else:
        if shutil.which("notify-send"):
            ok = subprocess.call(["notify-send", "-a", "autoloop", title, text]) == 0
    if not ok:
        print("  [通知命令没成功，以下是原文] %s / %s" % (title, text), flush=True)


def stream(url: str, token: str, rules: list, base: str, dry: bool,
           notify_answer: bool) -> None:
    """连事件流，收到就通知。这个函数只在连接断开时返回，外面负责重连。"""
    query = urllib.parse.urlencode({"rules": ",".join(rules)}) if rules else ""
    target = url.rstrip("/") + "/api/watch/events" + (("?" + query) if query else "")
    print("连上了，等你关注的任务出拍板…（Ctrl+C 退出）")
    print("  关注范围：%s" % ("、".join(rules) if rules else "全部任务"))
    seen = set()
    with get(target, token, timeout=READ_TIMEOUT) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if not line or line.startswith(":") or line.startswith("retry:"):
                continue
            if not line.startswith("data: "):
                continue
            try:
                ev = json.loads(line[6:])
            except ValueError:
                continue
            kind = ev.get("type")
            if kind == "gap":
                print("！漏了 %s 条（本地处理不过来）" % ev.get("dropped"))
                continue
            if kind == "ask":
                card = ev.get("card") or ""
                if card and card in seen:
                    continue
                if card:
                    seen.add(card)
                    if len(seen) > 500:      # 常驻进程别把一天的卡片名都攒着
                        seen = set(list(seen)[-200:])
                title = "等你拍板 · %s" % (ev.get("rule") or "自动化任务")
                body = "%s\n%s" % (ev.get("title") or "有新的拍板",
                                   (ev.get("text") or "").splitlines()[0][:120])
                print("\n[拍板] %s\n  %s" % (ev.get("title") or "", ev.get("text") or ""))
                print("  去回：%s/reply" % base)
                if not dry:
                    notify(title, body)
            elif kind == "answer" and notify_answer:
                print("\n[已拍板] %s %s" % (ev.get("rule") or "", ev.get("text") or ""))
                if not dry:
                    notify("已有人拍板 · %s" % (ev.get("rule") or ""),
                           (ev.get("text") or "")[:120])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m autoloop.watch_cli",
        description="只订阅你关心的自动化任务，出拍板时在本地弹系统通知。")
    ap.add_argument("--url", help="服务地址，例如 http://192.168.1.3:4200")
    ap.add_argument("--token", help="访问口令（config hub.accessTokenHash 对应的那个明文）")
    ap.add_argument("--rules", help="临时只关注这些任务，逗号分隔")
    ap.add_argument("--all", action="store_true", help="关注全部任务")
    ap.add_argument("--list", action="store_true", help="只列出可关注的任务")
    ap.add_argument("--dry-run", action="store_true", help="不弹系统通知，只打印")
    ap.add_argument("--notify-answer", action="store_true", help="有人拍板也提醒")
    ap.add_argument("--once", action="store_true", help="连一次、收一条就退出（自检用）")
    args = ap.parse_args(argv)

    conf = load_conf()
    url = (args.url or conf.get("url") or os.environ.get("AUTOLOOP_URL")
           or "http://127.0.0.1:4200").rstrip("/")
    token = (args.token or conf.get("token")
             or os.environ.get("AUTOLOOP_TOKEN") or "")

    try:
        rules_now = list_rules(url, token)
    except urllib.error.HTTPError as e:
        print("列任务失败：HTTP %s。口令不对或没开内网访问？" % e.code, file=sys.stderr)
        return 2
    except (urllib.error.URLError, OSError) as e:
        print("连不上 %s：%s" % (url, e), file=sys.stderr)
        return 2

    if args.list:
        for r in rules_now:
            print("%-20s %-6s %s" % (r.get("name", ""),
                                     "启用" if r.get("enabled", True) else "停用",
                                     r.get("when", "")))
        return 0

    if args.rules:
        rules = [x.strip() for x in args.rules.replace("，", ",").split(",") if x.strip()]
    elif args.all:
        rules = []
    elif conf.get("rules"):
        rules = [str(x) for x in conf["rules"]]
        print("沿用上次的关注：%s（要改就加 --rules 或删掉 %s）"
              % ("、".join(rules) if rules else "全部任务", CONFIG))
    else:
        rules = ask_rules(rules_now)

    if set(rules) - {r.get("name") for r in rules_now}:
        missing = set(rules) - {r.get("name") for r in rules_now}
        print("注意：这些任务现在不存在了：%s" % "、".join(sorted(missing)),
              file=sys.stderr)

    save_conf({"url": url, "token": token, "rules": rules,
               "updated": time.strftime("%Y-%m-%dT%H:%M:%S")})
    print("配置已存到 %s" % CONFIG)

    attempt = 0
    while True:
        try:
            stream(url, token, rules, url, args.dry_run, args.notify_answer)
            attempt = 0
        except KeyboardInterrupt:
            print("\n退出。")
            return 0
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                print("口令被拒（HTTP %s），检查 --token。" % e.code, file=sys.stderr)
                return 2
            print("服务端返回 HTTP %s，重连中…" % e.code, file=sys.stderr)
        except (urllib.error.URLError, OSError) as e:
            print("连接断了（%s），重连中…" % e, file=sys.stderr)
        if args.once:
            return 0
        wait = BACKOFF[min(attempt, len(BACKOFF) - 1)]
        attempt += 1
        time.sleep(wait)


if __name__ == "__main__":
    sys.exit(main())
