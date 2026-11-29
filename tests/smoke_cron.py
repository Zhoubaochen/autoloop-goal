"""定时真跑冒烟：起真 hub，不手动触发，等 cron 自己到点跑。

为什么要有这个测试：
之前的冒烟只验证了「规则能存、try 能跑」，从没验证过「到点会不会自动跑」。
结果 `manual=true` 把事件全拒了、cron 规则 sources 为空不匹配、hub 启动时
没有 cron 规则就不起定时源——三个问题全是靠用户踩出来的。
这个用例专门覆盖拼接处：cron 线程 → 匹配 → 建任务 → worker 跑完。

跑法：python3 tests/smoke_cron.py    （最长等 ~100 秒）
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

home = Path(tempfile.mkdtemp(prefix="autoloop-cron-"))
os.environ["AGENT_AUTOLOOP_HOME"] = str(home)
os.environ["AGENT_AUTOLOOP_LOG"] = "warn"
os.environ.pop("AGENT_AUTOLOOP_PROTOCOL", None)

from autoloop.config import Config  # noqa: E402
from autoloop.hub import Hub  # noqa: E402

# 钩子：Agent 直接回一个合法协议块，避免修复轮干扰
AGENT = ("import json, os\n"
         "open(os.environ['AGENT_AUTOLOOP_RECEIPT'], 'w', encoding='utf-8').write("
         "json.dumps({'notice': ['cron 到点跑了']}, ensure_ascii=False))\n"
         "print('问候：早上好')\n")

config = Config(
    agents={"echoer": {"use": "command", "command": ["python3", "-c", AGENT], "timeout": 60}},
    notify=[], env={},
)

# 关键场景：定时 + 勾了「允许手动」（用户就是这么配的）
(home / "rules.json").write_text(json.dumps({
    "rules": [
        {"name": "hello", "when": {"cron": "* * * * *", "manual": True},
         "agent": "echoer", "prompt": "发句问候"},
    ]
}, ensure_ascii=False), encoding="utf-8")

hub = Hub(config, home)
thread = threading.Thread(target=hub.run, daemon=True, name="hub")
thread.start()

print("hub 已启动，等 cron 自己触发（每分钟一次，最多等 100 秒）…")
deadline = time.time() + 100
job = None
while time.time() < deadline:
    for j in hub.kernel.jobs.values():
        if j.rule == "hello":
            job = j
            break
    if job is not None:
        break
    time.sleep(1)

if job is None:
    print("FAIL: 100 秒内定时任务一次都没触发")
    print("      说明 cron 源没跑，或规则没被事件匹配（manual 又挡了？）")
    hub.stop()
    sys.exit(1)

print(f"定时触发了: {job.id} status={job.status}")

# worker 应把它跑完（同一进程的后台线程）
deadline = time.time() + 60
while time.time() < deadline and job.status in ("queued", "running"):
    time.sleep(1)

if job.status != "done":
    print(f"FAIL: 定时任务没跑完，status={job.status} error={job.error}")
    hub.stop()
    sys.exit(1)

if "早上好" not in (job.reply or ""):
    print(f"FAIL: Agent 回复没落库，reply={job.reply!r}")
    hub.stop()
    sys.exit(1)

hub.stop()
thread.join(timeout=5)
print("SMOKE CRON PASS: 真 hub + 每分钟 cron，不手动触发也能到点跑完")
