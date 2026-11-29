"""重启自愈端到端：任务运行中把服务 kill -9，重启后必须立刻恢复。

覆盖用户真实场景：
  1. 任务 running 时服务被关掉 → 库里的状态停在 running；
  2. 重启后这个僵尸不能占着并发额度（否则该对象的新事件全被拒，看起来「不处理新的了」）；
  3. 僵尸要立刻回队列并被 worker 重跑，而不是等 30 分钟。

跑法：python3 tests/smoke_restart.py（也可被 tests/run_all.sh 调用）
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PORT = 4192


def post_event(type_: str, obj: str) -> dict:
    data = json.dumps({"type": type_, "object": obj}).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}/v1/events", data=data,
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode())


def get_jobs() -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/jobs", timeout=10) as r:
        return json.loads(r.read().decode())


def check(cond: bool, msg: str):
    if not cond:
        raise AssertionError(msg)


def start_hub(home: Path, log: Path) -> subprocess.Popen:
    f = open(log, "a", encoding="utf-8")
    env = dict(os.environ)
    env["AGENT_AUTOLOOP_HOME"] = str(home)
    env["AGENT_AUTOLOOP_LOG"] = "info"
    return subprocess.Popen(
        [sys.executable, "-m", "autoloop.cli", "up"],
        cwd=str(ROOT), env=env, stdout=f, stderr=subprocess.STDOUT)


def wait_up(timeout: float = 20) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/v1/health", timeout=2) as r:
                if json.loads(r.read().decode()).get("ok"):
                    return
        except Exception:
            time.sleep(0.4)
    raise AssertionError("hub 没起来")


def main() -> int:
    tmp = tempfile.TemporaryDirectory()
    home = Path(tmp.name)
    (home / "state").mkdir(parents=True, exist_ok=True)

    # Agent 必须跑一会儿：我们要在它 running 的时候杀服务。
    script = (
        "import time\n"
        "time.sleep(6)\n"
        "print('慢任务跑完了。')\n"
        "print('```agent-autoloop')\n"
        "print('{}')\n"
        "print('```')\n"
    )
    (home / "config.json").write_text(json.dumps({
        "agents": {"slow": {"use": "command",
                            "command": [sys.executable, "-c", script],
                            "timeout": 120}},
        "notify": [],
        "hub": {"host": "127.0.0.1", "port": PORT},
        "sources": [{"use": "http", "spec": {"host": "127.0.0.1", "port": PORT}}],
    }, ensure_ascii=False), encoding="utf-8")
    (home / "rules.json").write_text(json.dumps({"rules": [
        {"name": "慢任务", "when": {"sources": ["http"], "types": ["demo.start"]},
         "agent": "slow", "prompt": "跑个慢任务", "parallel": 1},
    ]}, ensure_ascii=False), encoding="utf-8")

    log1 = home / "hub1.log"
    log2 = home / "hub2.log"
    hub = start_hub(home, log1)
    try:
        wait_up()
        r = post_event("demo.start", "obj1")
        check(r.get("jobs") == 1, f"事件没建任务: {r}")

        # 等 worker 真的领到任务（running）
        deadline = time.time() + 15
        job_id = ""
        while time.time() < deadline:
            data = get_jobs()
            running = [j for j in data["jobs"] if j["status"] == "running"]
            if running:
                job_id = running[0]["id"]
                break
            time.sleep(0.5)
        check(bool(job_id), "任务没有进入 running，无法模拟「运行中关服务」")
        print("任务已 running:", job_id)

        # 模拟服务被强杀
        hub.send_signal(signal.SIGKILL)
        hub.wait(timeout=5)
        time.sleep(1)
    finally:
        if hub.poll() is None:
            hub.kill()

    # 重启：僵尸必须立刻回收，且新事件能派发
    hub2 = start_hub(home, log2)
    try:
        wait_up()
        # 僵尸回收后会被 worker 立刻重新领走（状态又变 running 是正常的重跑），
        # 所以这里看启动日志有没有回收记录，再确认它最终跑完。
        deadline = time.time() + 12
        reclaimed = False
        while time.time() < deadline:
            txt = log2.read_text(encoding="utf-8") if log2.exists() else ""
            if "回收了没人执行的运行中任务" in txt:
                reclaimed = True
                break
            time.sleep(0.4)
        check(reclaimed, "重启后没有回收那个僵尸任务（日志里没有回收记录）")
        print("重启后已回收僵尸任务（不需要等 30 分钟）")

        r = post_event("demo.start", "obj2")
        check(r.get("jobs") == 1,
              f"重启后新事件被僵尸占额度拒绝了（这就是「不处理新的」）: {r}")
        print("重启后新事件派发 OK:", r.get("event_id"))

        # 两个任务最终都要跑完
        deadline = time.time() + 40
        while time.time() < deadline:
            jobs = get_jobs()["jobs"]
            if len(jobs) >= 2 and all(j["status"] == "done" for j in jobs):
                break
            time.sleep(1)
        jobs = get_jobs()["jobs"]
        check(len(jobs) >= 2, f"任务数不对: {jobs}")
        check(all(j["status"] == "done" for j in jobs),
              f"任务没跑完: {[(j['id'], j['status']) for j in jobs]}")
        print("两个任务都已 done（僵尸被重跑，新事件也处理了）")
    finally:
        hub2.terminate()
        try:
            hub2.wait(timeout=5)
        except subprocess.TimeoutExpired:
            hub2.kill()

    txt = log2.read_text(encoding="utf-8")
    check("回收了没人执行的运行中任务" in txt, "启动日志里没有回收记录")
    print("SMOKE PASS: 运行中关服务 → 重启立刻回收僵尸 + 新事件照常处理")
    tmp.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
