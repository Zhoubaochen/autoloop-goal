"""排队：全局同时跑的轮次有上限，多出来的按先来后到排着，槽位一空自动开工。"""
from __future__ import annotations

import threading
import time

import pytest

from autoloop.factory.assistant import handle
from autoloop.factory.service import FactoryError, FactoryService


class Rig:
    """可控的假 Agent：每被调用一次就挂住，等测试放行。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.events: list[threading.Event] = []
        self.calls = 0

    def runner(self, prompt, cwd, job, cancel=None):
        ev = threading.Event()
        with self.lock:
            self.events.append(ev)
            self.calls += 1
        while not ev.wait(0.05):
            if cancel is not None and cancel.is_set():
                return {"ok": False, "error": "cancelled"}
        return {"ok": True, "output": "# 需求分析\n范围：导出记录筛选\n"}

    def release(self, i=0):
        with self.lock:
            ev = self.events[i]
        ev.set()

    def release_all(self):
        with self.lock:
            events = list(self.events)
        for ev in events:
            ev.set()


def _svc(tmp_path, rig=None, max_runs=2):
    return FactoryService(tmp_path / "f", agent_runner=(rig or Rig()).runner,
                          max_runs=max_runs)


def _project(svc, pid="p1"):
    svc.store.save_project({"id": pid, "name": pid, "repo": "", "baseBranch": "main"})


def _ticket(svc, tid, pid="p1", status="queued", **kw):
    svc.store.save_ticket({"id": tid, "project": pid, "title": kw.pop("title", f"工单 {tid}"),
                           "brief": "", "acceptance": [], "status": status,
                           "stage": "analysis", "attempts": [], "created_at": "2026-12-17T09:00:00+08:00",
                           **kw})


def _wait_until(fn, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.05)
    return False


def test_cap_queues_extra_start_calls(tmp_path):
    """上限 2，一次点 4 单（分属 4 个项目）：只有 2 个真在跑，另 2 个排队并给出位次。

    注意分项目：现在同一个项目还有单在跑时，第二单也会排队（项目级串行），
    那是另一条规则，这里要单独验全局名额。
    """
    rig = Rig()
    svc = _svc(tmp_path, rig, max_runs=2)
    for i in range(4):
        _project(svc, f"p{i}")
        _ticket(svc, f"t_{i}", pid=f"p{i}")

    first = svc.start_attempt("p0", "t_0", {}, actor="local")
    second = svc.start_attempt("p1", "t_1", {}, actor="local")
    third = svc.start_attempt("p2", "t_2", {}, actor="local")
    fourth = svc.start_attempt("p3", "t_3", {}, actor="local")

    assert first.get("attempt") and not first.get("queued")
    assert second.get("attempt") and not second.get("queued")
    assert third.get("queued") and third["queue_pos"] == 1
    assert fourth.get("queued") and fourth["queue_pos"] == 2
    assert third["running"] == 2 and third["cap"] == 2
    assert third.get("kind") == "cap"

    assert len(svc.queue_rows()) == 2
    assert svc.store.load_ticket("p2", "t_2")["status"] == "waiting"
    assert svc.store.load_ticket("p2", "t_2")["waiting"]["kind"] == "cap"
    rig.release_all()
    _wait_until(lambda: svc._active_runs() == 0)


def test_slot_free_pulls_next_from_queue(tmp_path):
    """一轮跑完腾出名额：队头自动开工，不是等人再点一次。"""
    rig = Rig()
    svc = _svc(tmp_path, rig, max_runs=1)
    for i in range(3):
        _project(svc, f"p{i}")
        _ticket(svc, f"t_{i}", pid=f"p{i}")

    svc.start_attempt("p0", "t_0", {}, actor="local")
    svc.start_attempt("p1", "t_1", {}, actor="local")
    svc.start_attempt("p2", "t_2", {}, actor="local")
    assert svc.store.load_ticket("p1", "t_1")["status"] == "waiting"
    assert svc.queue_positions()[("p2", "t_2")] == 2

    rig.release(0)  # 放第 1 单跑完（分析产出后停在待复核，线程结束）
    assert _wait_until(lambda: svc.store.load_ticket("p1", "t_1")["status"] != "waiting"), \
        "名额空出来后队头应当自动开工"
    assert _wait_until(lambda: svc.queue_positions().get(("p2", "t_2")) == 1)
    assert svc.store.load_ticket("p2", "t_2")["status"] == "waiting"
    rig.release_all()
    _wait_until(lambda: svc._active_runs() == 0)


def test_cancel_while_queued_just_leaves_queue(tmp_path):
    """排队的单说「终止」：直接从队里撤下来，不算一轮，不回 blocked。"""
    rig = Rig()
    svc = _svc(tmp_path, rig, max_runs=1)
    _project(svc, "p1")
    _project(svc, "p2")
    _ticket(svc, "t_0", pid="p1")
    _ticket(svc, "t_1", pid="p2")
    svc.start_attempt("p1", "t_0", {}, actor="local")
    svc.start_attempt("p2", "t_1", {}, actor="local")

    res = svc.cancel_attempt("p2", "t_1", actor="local")
    assert res.get("from_queue") is True
    t = svc.store.load_ticket("p2", "t_1")
    assert t["status"] == "queued" and "waiting" not in t
    assert svc.queue_positions() == {}
    with pytest.raises(FactoryError) as e:
        svc.cancel_attempt("p2", "t_1", actor="local")
    assert e.value.code == "not_running"
    rig.release_all()
    _wait_until(lambda: svc._active_runs() == 0)


def test_chat_run_says_queued_not_started(tmp_path):
    """对话里点开工但名额满了：回「排第几位」，不能假装已开工。"""
    rig = Rig()
    svc = _svc(tmp_path, rig, max_runs=1)
    _project(svc, "p1")
    _project(svc, "p2")
    _ticket(svc, "t_0", pid="p1")
    _ticket(svc, "t_1", pid="p2")
    svc.start_attempt("p1", "t_0", {}, actor="local")

    out = handle(svc, {"text": "跑一下 t_1", "project": "p2", "actor": "local"})
    assert "队列" in out["reply"] and "第 1 位" in out["reply"]
    assert out["_status"] == "waiting"
    rig.release_all()
    _wait_until(lambda: svc._active_runs() == 0)


def test_restart_dispatches_leftover_queue(tmp_path):
    """上一次进程里排着队、槽位空着：重启后接着放出来跑，不干等着。"""
    rig = Rig()
    svc = _svc(tmp_path, rig, max_runs=2)
    rig.events = []
    _project(svc)
    for i in range(2):
        _ticket(svc, f"t_{i}")

    def fast(prompt, cwd, job, cancel=None):
        return {"ok": True, "output": "# 需求分析\n范围：x\n"}

    svc._runner = fast
    _ticket(svc, "t_q", status="waiting",
            waiting={"at": "2026-12-17T09:00:00+08:00", "actor": "local", "note": "排队"})
    svc.recover_interrupted()
    _wait_until(lambda: svc.store.load_ticket("p1", "t_q")["status"] != "waiting")
    t = svc.store.load_ticket("p1", "t_q")
    assert t["status"] in {"awaiting_gate", "implementing", "blocked"}, t
    assert t.get("attempts"), t


def test_queue_survives_bad_queued_ticket(tmp_path):
    """队里夹着一条脏数据（工单文件读不出来）：队头照样能被放出来。"""
    rig = Rig()
    svc = _svc(tmp_path, rig, max_runs=1)
    _project(svc)
    _ticket(svc, "t_ok", status="waiting", waiting={"at": "2026-12-17T09:00:00+08:00"})
    (svc.store.project_dir("p1") / "tickets" / "t_corrupt.json").write_text("{坏的", encoding="utf-8")

    started = svc.dispatch_queue()
    assert started and started[0]["ticket"] == "t_ok"
    rig.release_all()
    _wait_until(lambda: svc._active_runs() == 0)


def test_max_runs_floor_is_one(tmp_path):
    """上限传负数不会把工厂锁死，最少留一个槽位；不传就用默认值。"""
    svc = FactoryService(tmp_path / "f", agent_runner=Rig().runner, max_runs=-3)
    assert svc.max_runs == 1
    assert FactoryService(tmp_path / "g", agent_runner=Rig().runner, max_runs=0).max_runs == 5


def test_auto_ticket_ids_do_not_collide_in_same_second(tmp_path):
    """同一秒里连着建多张单：自动 id 不能互相撞车报 ticket_exists。"""
    svc = _svc(tmp_path)
    _project(svc)
    ids = []
    for i in range(3):
        ids.append(svc.create_ticket("p1", {"title": f"第 {i} 条",
                                            "acceptance": [f"验收 {i}"]})["id"])
    assert len(set(ids)) == 3, ids
