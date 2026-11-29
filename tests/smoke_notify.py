"""通知器端到端冒烟（按钮点击回复链路）。

在模拟会话总线（dbus-run-session）里起 mock 通知守护进程，模拟用户点击按钮，
验证 notify_ask 收到 ActionInvoked 后真正执行了 agent-autoloop answer。

前置：python3 -m pip install dbus-next；系统有 dbus-run-session（桌面环境一般有）。
运行：  python tests/smoke_notify.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    if not shutil.which("dbus-run-session"):
        print("SKIP: 无 dbus-run-session（这是桌面环境测试，跳过）")
        return 0
    try:
        import dbus_next  # noqa: F401
    except ImportError:
        print("SKIP: 未安装 dbus-next（pip install dbus-next），跳过")
        return 0

    home = Path(tempfile.mkdtemp()) / "n"
    home.mkdir()
    script = (
        f"python3 {ROOT / 'tests' / 'mock_notify_daemon.py'} &\n"
        "DAEMON_PID=$!\n"
        "sleep 1.2\n"
        f"export AGENT_AUTOLOOP_HOME={home}\n"
        "timeout 15 python3 -m autoloop.notify_ask "
        "--card card_demo --title '继续吗' --text '下一步' "
        "--options '继续,暂停' --url 'http://127.0.0.1:4177/'\n"
        'echo "notify_ask_exit=$?"\n'
        "sleep 2\n"
        "kill $DAEMON_PID 2>/dev/null\n"
    )
    r = subprocess.run(["dbus-run-session", "--", "bash", "-c", script],
                        cwd=ROOT, capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=60)
    print(r.stdout)
    if r.returncode != 0:
        print("STDERR:", r.stderr)
        print("FAIL: dbus-run-session 执行失败"); return 1
    if "notify_ask_exit=0" not in r.stdout:
        print("FAIL: notify_ask 未收到按钮点击（应 exit 0）"); return 1
    if not (home / "autoloop.db").exists():
        print("FAIL: 点击后 answer 未执行（应生成 autoloop.db）"); return 1
    print("SMOKE PASS: 通知按钮点击 → answer 自动执行 全链路跑通")
    return 0


if __name__ == "__main__":
    sys.exit(main())
