"""第三轮暴力测试：状态机乱序点击、边删边跑、脏数据下的重启巡检。"""
from __future__ import annotations

import json
import threading
import time

import pytest

from autoloop.factory.assistant import handle
from autoloop.factory.service import FactoryError, FactoryService


def _svc(tmp_path, runner=None, hang=0.0):
    def default(p, cwd, j, cancel=None):
        time.sleep(hang)
        return {"ok": True, "output": "# 分析\nok"}

    return FactoryService(tmp_path / "f", agent_runner=runner or default)


def _project(svc, pid="p1", **kw):
    svc.store.save_project({"id": pid, "name": pid, "repo": "", "baseBranch": "main", **kw})


def _ticket(svc, tid="t_100", pid="p1", **kw):
    svc.store.save_ticket({"id": tid, "project": pid, "title": kw.pop("title", "导出记录"),
                           "brief": "", "acceptance": [], "status": kw.pop("status", "queued"),
                           "stage": kw.pop("stage", "analysis"), "attempts": [],
                           "created_at": "2026-12-16T10:00:00+08:00", **kw})


def test_reconcile_survives_corrupt_attempt(tmp_path):
    """重启巡检遇到 attempt.json 全是脏数据：跳过或降级，不能整轮巡检挂掉。"""
    svc = _svc(tmp_path)
    _project(svc)
    _ticket(svc, "t_100", status="implementing", stage="analysis", attempts=["abc"])
    d = svc.store.project_dir("p1") / "tickets" / "t_100" / "attempts" / "1"
    d.mkdir(parents=True)
    (d / "attempt.json").write_text(json.dumps({"attempt": "abc", "status": 5}), encoding="utf-8")
    fixed = svc.recover_interrupted()
    t = svc.store.load_ticket("p1", "t_100")
    assert t["status"] == "blocked"
    assert fixed


def test_delete_while_really_running_is_blocked(tmp_path):
    svc = _svc(tmp_path, hang=1.2)
    _project(svc)
    _ticket(svc, "t_100")
    svc.start_attempt("p1", "t_100", {}, actor="local")
    time.sleep(0.2)
    with pytest.raises(FactoryError) as e:
        svc.delete_ticket("p1", "t_100", actor="local")
    assert e.value.code == "ticket_running"
    with pytest.raises(FactoryError) as e2:
        svc.delete_project("p1", actor="local")
    assert e2.value.code == "project_running"
    svc.cancel_attempt("p1", "t_100", actor="local")
    time.sleep(1.4)
    assert svc.delete_ticket("p1", "t_100", actor="local")["ticket"] == "t_100"


def test_delete_project_racing_with_start(tmp_path):
    """一个线程删项目、一个线程同时开工：要么删成功，要么开工成功，不许两个都成/都崩。"""
    svc = _svc(tmp_path, hang=0.8)
    _project(svc)
    _ticket(svc, "t_100")
    out = {}

    def deleter():
        try:
            svc.delete_project("p1", actor="local")
            out["delete"] = "ok"
        except FactoryError as exc:
            out["delete"] = exc.code

    def starter():
        try:
            svc.start_attempt("p1", "t_100", {}, actor="local")
            out["start"] = "ok"
        except FactoryError as exc:
            out["start"] = exc.code

    a, b = threading.Thread(target=deleter), threading.Thread(target=starter)
    a.start()
    b.start()
    a.join()
    b.join()
    assert set(out) == {"delete", "start"}
    if out["delete"] == "ok":
        assert not svc.store.load_project("p1")
        assert out["start"] in {"project_missing", "ticket_missing"}
    else:
        assert out["delete"] == "project_running"


def test_rewind_to_bogus_stage_is_clear(tmp_path):
    svc = _svc(tmp_path)
    _project(svc)
    _ticket(svc, "t_100", status="blocked", stage="dev")
    with pytest.raises(FactoryError) as e:
        svc.rewind("p1", "t_100", "foo", "乱写", actor="local")
    assert e.value.code
    assert svc.store.load_ticket("p1", "t_100")["stage"] == "dev"


def test_note_on_merged_ticket_does_not_unmerge(tmp_path):
    """合完的单还能补需求的话，会把它变回在跑，等于把已合并的东西又改一遍。"""
    svc = _svc(tmp_path)
    _project(svc)
    _ticket(svc, "t_100", status="merged", stage="merge")
    try:
        svc.add_note("p1", "t_100", {"text": "再加个导出格式", "rerun": True}, actor="local")
    except FactoryError as exc:
        assert exc.code
    t = svc.store.load_ticket("p1", "t_100")
    assert t["status"] == "merged", "已合并的工单不能被悄悄改回运行态"


def test_cancel_twice_second_clear(tmp_path):
    svc = _svc(tmp_path, hang=0.9)
    _project(svc)
    _ticket(svc, "t_100")
    svc.start_attempt("p1", "t_100", {}, actor="local")
    time.sleep(0.2)
    svc.cancel_attempt("p1", "t_100", actor="local")
    with pytest.raises(FactoryError) as e:
        svc.cancel_attempt("p1", "t_100", actor="local")
    assert e.value.code
    time.sleep(1.0)


def test_assistant_delete_garbage_project_name(tmp_path):
    """说删一个根本不存在的项目：给可读错误，不能抛 ValueError。"""
    svc = _svc(tmp_path)
    _project(svc)
    _project(svc, "p2")
    with pytest.raises(FactoryError) as e:
        handle(svc, "把「张三的项目」删了")
    assert e.value.code in {"project_ambiguous", "project_missing", "project_id_unknown"}
    assert svc.store.load_project("p1") and svc.store.load_project("p2")


def test_start_attempt_on_ticket_of_other_project(tmp_path):
    """拿 A 项目的工单去 B 项目开工：必须是「这个项目里没这单」，不能新建出孤儿。"""
    svc = _svc(tmp_path)
    _project(svc, "a")
    _project(svc, "b")
    _ticket(svc, "t_1", pid="a")
    with pytest.raises(FactoryError) as e:
        svc.start_attempt("b", "t_1", {}, actor="local")
    assert e.value.code == "ticket_missing"
    assert not svc.store.project_dir("b").joinpath("tickets", "t_1").exists()

