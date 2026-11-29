"""通知按钮端到端：Agent 回复里的链接能不能点开。

在模拟会话总线里起 mock 通知守护进程（它 0.5 秒后点第一个按钮），
PATH 里放一个假的 xdg-open 把收到的 URL 记下来，验证：
回复正文里写了「详情见 http://...」时，第一个按钮就是这个链接，点了真的打开它
（而不是只会打开管理页）。正文没有链接时才退到「打开页面」。

运行：  python tests/smoke_notify_open.py
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LINK = "http://10.1.2.3:8080/logs"        # Agent 正文里的链接
MANAGER = "http://127.0.0.1:4300/?job=job_demo"   # 管理页兜底


def main() -> int:
    if not shutil.which("dbus-run-session"):
        print("SKIP: 无 dbus-run-session（桌面环境测试，跳过）")
        return 0
    try:
        import dbus_next  # noqa: F401
    except ImportError:
        print("SKIP: 未安装 dbus-next")
        return 0

    tmp = Path(tempfile.mkdtemp())
    opener = tmp / "xdg-open"
    target = tmp / "opened.txt"
    opener.write_text(f'#!/bin/sh\necho "$1" > "{target}"\n', encoding="utf-8")
    opener.chmod(opener.stat().st_mode | stat.S_IEXEC)

    home = tmp / "home"
    home.mkdir()
    script = (
        f"python3 {ROOT / 'tests' / 'mock_notify_daemon.py'} &\n"
        "DAEMON_PID=$!\n"
        "sleep 1.2\n"
        f"export AGENT_AUTOLOOP_HOME={home}\n"
        f"export PATH={tmp}:$PATH\n"
        "timeout 15 python3 -m autoloop.notify_ask "
        "--title '任务结果 · demo' --text '日志有问题，详情见 "
        f"{LINK}' --url '{MANAGER}' --link '{LINK}'\n"
        'echo "notify_ask_exit=$?"\n'
        "sleep 1\n"
        "kill $DAEMON_PID 2>/dev/null\n"
    )
    r = subprocess.run(["dbus-run-session", "--", "bash", "-c", script],
                       cwd=ROOT, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=60)
    print(r.stdout)
    if r.returncode != 0:
        print("STDERR:", r.stderr[-800:])
        print("FAIL: dbus-run-session 执行失败")
        return 1
    if "打开 10.1.2.3:8080" not in r.stdout:
        print("FAIL: 正文里的链接没做成按钮")
        return 1
    if "notify_ask_exit=0" not in r.stdout:
        print("FAIL: notify_ask 没收到点击")
        return 1
    if "timeout=0" not in r.stdout:
        print("FAIL: 通知还在 60 秒后自动消失（timeout 应为 0）")
        return 1
    logf = home / "state" / "notify.log"
    if not logf.exists() or "点了按钮" not in logf.read_text(encoding="utf-8"):
        print("FAIL: 点击没写 notify.log，出问题没法排查")
        return 1
    if not target.exists() or target.read_text().strip() != LINK:
        print(f"FAIL: 点开后打开的链接不对（期望 {LINK}，实际 "
              f"{target.read_text().strip() if target.exists() else '没打开'}）")
        return 1
    print("NOTIFY-OPEN SMOKE PASS: 点通知按钮 → 浏览器打开 Agent 回复里的链接")
    return 0


if __name__ == "__main__":
    sys.exit(main())
