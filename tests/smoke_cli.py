"""端到端冒烟：CLI 全流程（无需 iCode，用假 Agent 模拟）。

覆盖：add(添加定时任务) -> check -> try(出卡片/挂起) -> status -> answer(续跑)
     -> status -> resolve -> why -> rm(删除规则)
运行：  python tests/smoke_cli.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

ASK_SCRIPT = (
    "print('这轮活干完了，下一步要拍板'); "
    "print('```agent-autoloop'); "
    "print('{\"ask\":[{\"title\":\"是否继续\",\"text\":\"下一步动作较大\","
    "\"options\":[\"继续\",\"暂停\"]}], \"notice\":[\"任务进行中\"]}'); "
    "print('```')"
)


def main() -> int:
    home = Path(tempfile.mkdtemp()) / "smoke-home"
    home.mkdir()
    (home / "rules.json").write_text(json.dumps({
        "rules": [{
            "name": "demo",
            "when": {"manual": True},
            "to": "tester",
            "agent": "fake",
            "prompt": "演示任务 {object}",
            "parallel": 1,
        }]
    }), encoding="utf-8")
    (home / "config.json").write_text(json.dumps({
        "agents": {"fake": {"use": "command",
                            "command": [sys.executable, "-c", ASK_SCRIPT]}},
        "channels": {},
        "notify": [],
        "hub": {"host": "127.0.0.1", "port": 4178},
    }), encoding="utf-8")
    env = {**os.environ, "AGENT_AUTOLOOP_HOME": str(home)}

    def run(*args) -> subprocess.CompletedProcess:
        r = subprocess.run([sys.executable, "-m", "autoloop", *args],
                           cwd=ROOT, env=env, capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        print(f"\n$ agent-autoloop {' '.join(args)}  (exit {r.returncode})")
        print(r.stdout.strip())
        if r.returncode != 0:
            print("STDERR:", r.stderr.strip())
        return r

    # 1) add 添加定时任务（含区间 cron）
    r = run("add", "daily-check", "--cron", "30 18 * * 1-5",
            "--prompt", "下班前检查今天的日志和告警，有问题发卡片",
            "--agent", "fake")
    if r.returncode != 0:
        print("FAIL: add 应成功"); return 1

    # 2) add 重复名应报错，--replace 可覆盖
    r = run("add", "daily-check", "--cron", "0 9 * * *",
            "--prompt", "覆盖版")
    if r.returncode == 0:
        print("FAIL: 同名 add 应报错"); return 1
    r = run("add", "daily-check", "--cron", "0 9 * * *",
            "--prompt", "覆盖版", "--replace")
    if r.returncode != 0:
        print("FAIL: --replace 应成功"); return 1

    # 3) 非法 cron 应报错
    r = run("add", "bad", "--cron", "not-cron", "--prompt", "x")
    if r.returncode == 0:
        print("FAIL: 非法 cron 应报错"); return 1

    # 4) check 校验新规则
    r = run("check")
    if r.returncode != 0:
        return 1

    # 5) try 手动规则 -> 卡片
    r = run("try", "demo")
    if "是否继续" not in r.stdout:
        print("FAIL: try 后应出现卡片"); return 1

    # 6) status 取卡片
    r = run("status")
    card_line = [ln for ln in r.stdout.splitlines() if "卡片" in ln]
    if not card_line:
        print("FAIL: status 里应有卡片"); return 1
    card_id = card_line[0].split("卡片")[1].strip().split()[0]

    # 7) answer 续跑
    r = run("answer", card_id, "0")
    if "跟进处理" not in r.stdout:
        print("FAIL: answer 应续跑"); return 1

    # 8) 续跑后又发卡片
    r = run("status")
    card_line = [ln for ln in r.stdout.splitlines() if "卡片" in ln]
    if not card_line:
        print("FAIL: 续跑后又发卡片"); return 1
    card_id2 = card_line[0].split("卡片")[1].strip().split()[0]

    # 9) resolve 关闭
    run("resolve", card_id2, "冒烟结束")
    r = run("status")
    if "没有待拍板" not in r.stdout:
        print("FAIL: resolve 后应无卡片"); return 1

    # 10) why 重放事实链
    job_line = [ln for ln in r.stdout.splitlines() if "  job_" in ln]
    if not job_line:
        print("FAIL: status 应显示最近任务"); return 1
    job_id = job_line[0].strip().split()[0]
    r = run("why", job_id)
    if "[event]" not in r.stdout or "[job]" not in r.stdout:
        print("FAIL: why 应重放出事件与任务事实"); return 1

    # 11) rm 删除
    r = run("rm", "daily-check")
    if r.returncode != 0:
        print("FAIL: rm 应成功"); return 1
    r = run("rm", "daily-check")
    if r.returncode == 0:
        print("FAIL: 删除不存在的规则应报错"); return 1

    print("\nSMOKE PASS: CLI 全流程（含 add/rm 定时任务管理）跑通")
    return 0


if __name__ == "__main__":
    sys.exit(main())
