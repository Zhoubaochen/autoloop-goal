"""iCode 角色（-a）与工作目录（-C）的端到端冒烟。

用户在建定时任务时就该能选 Code/Explore/General/QA 和工作目录，
所以这里从「页面提交规则」一路走到「真正的进程收到什么参数」，
用一个假的 iCode 可执行文件把 argv 记下来再核对。

运行：  python tests/smoke_icode.py
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FAKE_ICODE = '''#!/usr/bin/env python3
import os, sys
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "argv.txt"), "w", encoding="utf-8") as f:
    f.write("\\n".join(sys.argv[1:]))
print("看过了，没有异常")
print("```agent-autoloop")
print("{}")
print("```")
'''


def main() -> int:
    try:
        import flask  # noqa: F401
    except ImportError:
        print("SKIP: 未安装 flask")
        return 0

    from autoloop.config import Config
    from autoloop.kernel import Kernel
    from autoloop.sources.http import HttpSource
    from autoloop.store import Store
    from autoloop.webapp import create_app
    from autoloop.worker import Worker

    home = Path(tempfile.mkdtemp()) / "icode-home"
    home.mkdir()
    work = home / "proj"
    work.mkdir()
    fake = home / "fake_icode"
    fake.write_text(FAKE_ICODE, encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)

    (home / "rules.json").write_text(json.dumps({"rules": []}), encoding="utf-8")
    (home / "config.json").write_text(json.dumps({
        "agents": {"icode": {"use": "icode", "binary": str(fake), "timeout": 30}},
        "channels": {}, "notify": [],
        "hub": {"host": "127.0.0.1", "port": 4181},
    }), encoding="utf-8")
    os.environ["AGENT_AUTOLOOP_HOME"] = str(home)

    config = Config.load(home / "config.json")
    store = Store(home / "autoloop.db")
    kernel = Kernel(config, store)
    kernel.reload_rules()
    worker = Worker(kernel, config)
    c = create_app(HttpSource(kernel, config, {})).test_client()

    def assert_ok(cond, msg):
        if not cond:
            raise AssertionError(msg)

    def argv_of():
        p = home / "argv.txt"
        return p.read_text(encoding="utf-8").split("\n") if p.exists() else []

    def after(flag, argv):
        """取 flag 后面那个参数。提示词是多行文本，不能按固定下标取。"""
        return argv[argv.index(flag) + 1] if flag in argv else None

    # 1) 页面上建规则时能选角色 + 工作目录
    r = c.post("/api/rules", json={
        "name": "icode-explore", "when": {"manual": True},
        "agent": "icode", "cwd": str(work), "agentType": "explore",
        "prompt": "看看今天的日志",
    })
    assert_ok(r.status_code == 200, f"建规则失败: {r.get_json()}")
    assert_ok(r.get_json()["rule"]["agentType"] == "Explore",
              f"角色没被规范化: {r.get_json()['rule']}")

    r = c.get("/api/rules")
    rule = [x for x in r.get_json()["rules"] if x["name"] == "icode-explore"][0]
    assert_ok(rule.get("agentType") == "Explore", f"规则里没存角色: {rule}")
    assert_ok(rule.get("cwd") == str(work), f"规则里没存目录: {rule}")
    print("页面建规则可设 -a / -C OK")

    # 2) 试跑 → 任务 → 真的进程收到 -a Explore -C <目录>
    r = c.post("/api/rules/icode-explore/try")
    assert_ok(r.status_code == 200, f"试跑失败: {r.get_json()}")
    worker.run_once()
    argv = argv_of()
    assert_ok(argv and argv[0] == "run", f"iCode 命令开头不对: {argv[:3]}")
    assert_ok(after("-a", argv) == "Explore", f"没把角色传成 -a Explore: {argv[-6:]}")
    assert_ok(after("-C", argv) == str(work), f"没把目录传成 -C: {argv[-6:]}")
    assert_ok("-q" in argv, f"少了 -q（会刷进度）: {argv[-4:]}")
    print("真进程收到 -a Explore -C <cwd> OK")

    # 3) 任务上记着角色，执行记录能看到
    jobs = list(kernel.jobs.values())
    j = [x for x in jobs if x.rule == "icode-explore"][0]
    assert_ok(j.agent_type == "Explore", f"任务没记角色: {j.agent_type}")
    r = c.get(f"/api/jobs/{j.id}")
    assert_ok(r.get_json()["job"]["agent_type"] == "Explore", "详情里看不到角色")
    # 实际执行的完整命令要记在任务上，方便自查有没有带 -a / -C
    cmd = r.get_json()["job"].get("command") or ""
    assert_ok("-a Explore" in cmd, f"任务里没记完整命令或没带 -a: {cmd}")
    assert_ok(f"-C {work}" in cmd, f"任务里没记 -C 或目录不对: {cmd}")

    # 列表和执行记录里也要有，否则页面上看不出这条跑的是哪个角色
    r = c.get("/api/jobs")
    row = [x for x in r.get_json()["jobs"] if x["id"] == j.id][0]
    assert_ok(row.get("agent_type") == "Explore", f"列表里看不到角色: {row}")
    print("执行记录带角色 OK（列表 + 详情）")

    # 4) 角色写错 → 400，别悄悄当 Code 跑
    r = c.post("/api/rules", json={
        "name": "icode-bad", "when": {"manual": True}, "agent": "icode",
        "agentType": "乱写", "prompt": "x",
    })
    assert_ok(r.status_code == 400, f"非法角色应 400，实际 {r.status_code}")
    assert_ok("agentType" in r.get_json()["error"], f"错误信息没说清原因: {r.get_json()}")
    print("非法角色被拒 OK")

    # 5) 不填 cwd 时不带 -C
    r = c.post("/api/rules", json={
        "name": "icode-nocwd", "when": {"manual": True}, "agent": "icode",
        "agentType": "General", "prompt": "整理一下",
    })
    assert_ok(r.status_code == 200, f"建规则失败: {r.get_json()}")
    (home / "argv.txt").unlink()
    c.post("/api/rules/icode-nocwd/try")
    worker.run_once()
    argv = argv_of()
    assert_ok("-C" not in argv, f"没填目录却带了 -C: {argv[-4:]}")
    assert_ok(after("-a", argv) == "General", f"角色不对: {argv[-4:]}")
    print("不填 cwd 时不传 -C OK")

    store.close()
    print("ICODE SMOKE PASS: 建规则选 -a/-C → 真进程参数正确")
    return 0


if __name__ == "__main__":
    sys.exit(main())
