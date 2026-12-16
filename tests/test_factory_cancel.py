from __future__ import annotations

import threading
import time

import pytest

from autoloop.factory.service import FactoryError, FactoryService, RUNNING_STATUS


def _make(tmp_path, runner):
    svc = FactoryService(tmp_path / "f", agent_runner=runner)
    svc.store.save_project({"id": "p1", "name": "演示", "repo": "", "baseBranch": "main", "budget": 10})
    svc.store.save_ticket({"id": "t1", "project": "p1", "title": "终止演示", "brief": "改点东西",
                           "acceptance": ["a"], "status": "queued", "stage": "analysis",
                           "attempts": [], "gate": {}, "author": "local",
                           "created_at": "2026-12-16T10:00:00+08:00"})
    return svc


def _blocking_runner(seen: dict):
    def run(prompt, cwd, job_id, cancel=None):
        seen["started"] = True
        deadline = time.time() + 15
        while time.time() < deadline:
            if cancel is not None and cancel.is_set():
                seen["canceled"] = True
                return {"ok": False, "error": "被取消", "output": ""}
            time.sleep(0.02)
        return {"ok": True, "output": "# 需求分析\n- 做点东西"}
    return run


def test_cancel_stops_round_and_allows_rerun(tmp_path):
    seen: dict = {}
    svc = _make(tmp_path, _blocking_runner(seen))
    svc.start_attempt("p1", "t1", actor="local")
    for _ in range(100):
        if seen.get("started"):
            break
        time.sleep(0.05)
    assert seen.get("started"), "Agent 没起来"

    res = svc.cancel_attempt("p1", "t1", actor="local")
    assert res["canceled"] is True
    t = svc.store.load_ticket("p1", "t1")
    assert t["status"] not in RUNNING_STATUS, "终止后不能还挂在跑动状态"
    assert t["status"] == "blocked"
    assert "强制终止" in t["blocked"]
    a = svc.store.read_attempt("p1", "t1", 1)
    assert a["status"] == "cancelled"
    assert a["error_code"] == "cancelled"
    assert seen.get("canceled"), "取消开关没传到 Agent"

    # 终止之后必须还能接着跑，否则等于把人卡死
    again = svc.start_attempt("p1", "t1", actor="local")
    assert again["attempt"]["attempt"] == 2
    assert svc.store.load_ticket("p1", "t1")["status"] == "implementing"
    svc.cancel_attempt("p1", "t1", actor="local")


def test_cancel_refuses_when_not_running(tmp_path):
    svc = _make(tmp_path, lambda *a, **k: {"ok": True, "output": "# 需求分析\nx"})
    with pytest.raises(FactoryError) as e:
        svc.cancel_attempt("p1", "t1")
    assert e.value.code == "not_running"

def test_cancelled_round_does_not_eat_budget(tmp_path):
    seen: dict = {}
    svc = FactoryService(tmp_path / "f", agent_runner=_blocking_runner(seen))
    svc.store.save_project({"id": "p1", "name": "演示", "repo": "", "baseBranch": "main", "budget": 1})
    svc.store.save_ticket({"id": "t1", "project": "p1", "title": "t", "brief": "b", "acceptance": ["a"],
                           "status": "queued", "stage": "analysis", "attempts": [], "gate": {},
                           "created_at": "2026-12-16T10:00:00+08:00"})
    svc.start_attempt("p1", "t1")
    for _ in range(100):
        if seen.get("started"):
            break
        time.sleep(0.05)
    svc.cancel_attempt("p1", "t1")
    # 预算只有 1 次，终止不算一次，所以还能再跑
    again = svc.start_attempt("p1", "t1")
    assert again["attempt"]["attempt"] == 2
    svc.cancel_attempt("p1", "t1")
