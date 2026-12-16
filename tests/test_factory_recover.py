"""服务重启巡检：上一进程留下的「跑到一半」工单必须能被收拾干净。

线上真实翻车的样子是：Agent 在改代码时服务被强杀，重启后工单永远停在
「进行中」，页面按钮全灰、接口一律回 ticket_running，只能手改 JSON 才救得回来。
这里把那种盘上状态直接造出来，验证恢复逻辑。
"""

from __future__ import annotations

import threading

from autoloop.factory import service as service_mod
from autoloop.factory.service import FactoryService


def _seed(root, status="implementing", stage="dev", attempt_status="running"):
    svc = FactoryService(root, agent_runner=lambda *a, **k: {"ok": True})
    svc.store.save_project({"id": "p1", "name": "演示项目", "repo": "",
                            "baseBranch": "main", "budget": 10})
    svc.store.save_ticket({
        "id": "t1", "project": "p1", "title": "跑到一半被杀的工单",
        "status": status, "stage": stage,
        "attempt": 1, "attempts": [1], "author": "local", "brief": "随便",
        "acceptance": ["能跑"], "created_at": "2026-12-16T10:00:00+08:00",
    })
    svc.store.save_attempt("p1", "t1", 1, {
        "attempt": 1, "status": attempt_status, "stage": stage,
        "started_at": "2026-12-16T10:00:00+08:00", "ended_at": "",
        "duration_sec": 0, "branch": "factory/t1-1", "changes": [], "commit": "",
        "error": "", "artifact": "",
    })
    return svc


def test_restart_marks_orphan_ticket_blocked(tmp_path):
    root = tmp_path / "factory"
    _seed(root)
    # 新进程：内存里没有任何活线程，等价于「服务重启」；巡检在构造时就跑
    svc = FactoryService(root, agent_runner=lambda *a, **k: {"ok": True})

    ticket = svc.store.load_ticket("p1", "t1")
    assert ticket["status"] == "blocked"
    assert "服务重启" in ticket["blocked"] and "开发" in ticket["blocked"]

    attempt = svc.store.read_attempt("p1", "t1", 1)
    assert attempt["status"] == "failed"
    assert attempt["error_code"] == "service_restart"
    assert attempt["ended_at"], "中断的轮次必须补结束时间，否则页面时长永远在涨"


def test_restart_leaves_live_run_alone(tmp_path):
    root = tmp_path / "factory"
    _seed(root)

    # 同进程里真在跑（线程还活着）：巡检不能把它判死
    from pathlib import Path
    key = (str(Path(root).expanduser()), "p1", "t1")
    thread = threading.Thread(target=threading.Event().wait, args=(30,), daemon=True)
    thread.start()
    service_mod._LIVE_RUNS[key] = thread
    try:
        svc = FactoryService(root, agent_runner=lambda *a, **k: {"ok": True})
        assert svc.recover_interrupted() == []
        assert svc.store.load_ticket("p1", "t1")["status"] == "implementing"
    finally:
        service_mod._LIVE_RUNS.pop(key, None)


def test_recovered_ticket_can_run_again(tmp_path):
    root = tmp_path / "factory"
    svc = _seed(root)
    svc.recover_interrupted()
    # 恢复完必须能直接点「再跑一轮」，不能再撞 ticket_running
    reloaded = FactoryService(root, agent_runner=lambda *a, **k: {"ok": True})
    assert reloaded.recover_interrupted() == []
    assert reloaded.store.load_ticket("p1", "t1")["status"] == "blocked"


def test_win_job_assign_smoke():
    from autoloop import agent as agent_mod
    if agent_mod.os.name != "nt":
        return
    import subprocess
    import sys
    proc = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(3)"])
    try:
        assert agent_mod._win_job_assign(proc.pid) is True
    finally:
        proc.kill()
        proc.wait()
