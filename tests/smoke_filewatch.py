"""文件监控源冒烟：配置里的 filewatch 真的会触发任务。

历史坑：配置示例是 `"sources": {"files": {"use": "filewatch", ...}}`，
hub 却只认 `"filewatch"` 这个键名 → 用户配了等于没配（静默不工作）。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop.config import Config  # noqa: E402
from autoloop.hub import Hub  # noqa: E402  （只取 _start_sources 的等价逻辑）
from autoloop.kernel import Kernel  # noqa: E402
from autoloop.sources.filewatch import FilewatchSource  # noqa: E402
from autoloop.store import Store  # noqa: E402


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


def main() -> int:
    home = Path(tempfile.mkdtemp()) / "fw"
    home.mkdir(parents=True)
    watch = home / "watch"
    watch.mkdir()
    (home / "rules.json").write_text(json.dumps({"rules": [
        {"name": "新文件", "when": {"sources": ["filewatch"],
                                   "dirs": [str(watch)],
                                   "types": ["file.changed"]},
         "agent": "fake", "prompt": "处理一下新文件"},
    ]}, ensure_ascii=False), encoding="utf-8")
    (home / "config.json").write_text(json.dumps({
        "agents": {"fake": {"use": "command",
                            "command": [sys.executable, "-c", "print('处理完了')"]}},
        "channels": {}, "notify": [],
        "hub": {"host": "127.0.0.1", "port": 4195},
        # 关键：用示例里的写法（键名不是 filewatch，靠 use 识别）
        "sources": {"files": {"use": "filewatch", "dir": str(watch),
                              "types": "file.changed", "interval": 1}},
    }, ensure_ascii=False), encoding="utf-8")
    os.environ["AGENT_AUTOLOOP_HOME"] = str(home)

    config = Config.load(home / "config.json")
    hub = Hub(config, home)
    hub._start_sources()          # 只组装源，不启动 HTTP/cron，避免占用端口
    kinds = [type(s).__name__ for s in hub.sources]
    check("FilewatchSource" in kinds,
          f"配置里 use=filewatch 的源没有启动（实际启动：{kinds}）")
    print("文件源已按 use 识别并启动:", kinds)

    fw = [s for s in hub.sources if isinstance(s, FilewatchSource)][0]
    (watch / "a.txt").write_text("hello", encoding="utf-8")
    deadline = time.time() + 6
    while time.time() < deadline:
        jobs = [j for j in hub.kernel.jobs.values() if j.rule == "新文件"]
        if jobs:
            break
        time.sleep(0.4)
    jobs = [j for j in hub.kernel.jobs.values() if j.rule == "新文件"]
    check(jobs, "文件变了但没建任务（文件事件没有派发出去）")
    print("文件变更 → 建任务 OK:", jobs[0].status)

    hub.stop()
    print("SMOKE PASS: filewatch 按 use 识别 + 文件变更真的触发任务")
    return 0


if __name__ == "__main__":
    sys.exit(main())
