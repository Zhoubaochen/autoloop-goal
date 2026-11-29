"""整链路验证：真 hub + 真 D-Bus 通知器 + mock 通知守护，点按钮 → 打开浏览器。

和 smoke_notify_open 的区别：那个只调 notify_ask 子进程；这个从 hub 启动、跑真任务、
走通道层发通知开始，验证链接是「任务里 agent 回复的那条」、按钮真的能点开。

运行：  python tests/smoke_notify_hub.py
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = 4305
LINK = "http://10.1.2.3:8080/logs/detail"


def post(url, payload):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=8))


def wait_ok(url, seconds=12):
    for _ in range(int(seconds * 10)):
        try:
            urllib.request.urlopen(url, timeout=2).read()
            return True
        except Exception:
            time.sleep(0.1)
    return False


def main() -> int:
    if not shutil.which("dbus-run-session"):
        print("SKIP: 无 dbus-run-session")
        return 0
    try:
        import dbus_next  # noqa: F401
    except ImportError:
        print("SKIP: 未安装 dbus-next")
        return 0

    tmp = Path(tempfile.mkdtemp())
    home = tmp / "home"
    home.mkdir()
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    opened = tmp / "opened.txt"
    opener = bin_dir / "xdg-open"
    opener.write_text(f'#!/bin/sh\necho "$1" >> "{opened}"\n', encoding="utf-8")
    opener.chmod(opener.stat().st_mode | stat.S_IEXEC)

    (home / "config.json").write_text(json.dumps({
        "agents": {"a": {"use": "command",
                         "command": ["/bin/sh", "-c", f"echo 日志有异常，详情见 {LINK}"],
                         "timeout": 30}},
        "hub": {"port": PORT}, "notify": ["desktop"],
    }, ensure_ascii=False), encoding="utf-8")
    (home / "rules.json").write_text(json.dumps({
        "rules": [{"name": "demo", "when": {"manual": True}, "prompt": "查日志"}]
    }, ensure_ascii=False), encoding="utf-8")

    env_file = tmp / "env.sh"
    env_file.write_text(
        f"export AGENT_AUTOLOOP_HOME={home}\n"
        f"export PATH={bin_dir}:$PATH\n"
        "export DISPLAY=:0\n"
        f"cd {ROOT}\n", encoding="utf-8")

    script = (
        f". {env_file}\n"
        f"python3 {ROOT / 'tests' / 'mock_notify_daemon.py'} &\n"
        "DAEMON_PID=$!\n"
        "sleep 1.2\n"
        f"python3 -m autoloop.cli up > {tmp / 'hub.log'} 2>&1 &\n"
        "HUB_PID=$!\n"
        f"sleep 8\n"
        f"curl -s -X POST http://127.0.0.1:{PORT}/api/rules/demo/try > /dev/null\n"
        "sleep 12\n"                       # 等任务跑完 + 通知发出 + mock 点击 + xdg-open
        "kill $HUB_PID $DAEMON_PID 2>/dev/null\n"
        "sleep 1\n"
    )
    r = subprocess.run(["dbus-run-session", "--", "bash", "-c", script],
                       cwd=ROOT, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=120)
    print(r.stdout[-3000:])

    hub_log = (tmp / "hub.log").read_text(encoding="utf-8", errors="replace") \
        if (tmp / "hub.log").exists() else ""
    notify_log = (home / "state" / "notify.log").read_text(encoding="utf-8",
                                                            errors="replace") \
        if (home / "state" / "notify.log").exists() else ""

    ok = True
    if "D-Bus 通知器失败" in hub_log:
        print("FAIL: hub 侧 D-Bus 通知器失败，走了降级：")
        print(hub_log[-800:])
        ok = False
    if "点了按钮" not in notify_log:
        print(f"FAIL: 没收到按钮点击（notify.log={notify_log!r}）")
        ok = False
    if not opened.exists():
        print("FAIL: 浏览器没被调起（xdg-open 没执行）")
        ok = False
    else:
        got = opened.read_text(encoding="utf-8").split()
        if LINK not in got:
            print(f"FAIL: 打开的不是 agent 回复里的链接（期望 {LINK}，实际 {got}）")
            ok = False
    if not ok:
        print("--- notify.log ---"); print(notify_log[-500:])
        print("--- hub.log ---"); print(hub_log[-1200:])
        return 1
    print("NOTIFY-HUB SMOKE PASS: hub→通道→D-Bus 通知→点按钮→浏览器打开回复里的链接")
    return 0


if __name__ == "__main__":
    sys.exit(main())
