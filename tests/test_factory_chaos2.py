"""第二轮暴力测试：专挑「数据被写坏、操作顺序乱来、并发抢同一对象」的场景。

第一轮（test_factory_chaos.py）验的是「坏数据不崩」和「并发只放一个」。
这一轮继续往下压：坏到类型都不对的 json、目录当文件、状态机被乱序点、
指标分母为 0、标题里塞 JS、大批量工单的耗时。
"""
from __future__ import annotations

import json
import threading
import time

import pytest

from autoloop.factory.assistant import handle
from autoloop.factory.service import FactoryError, FactoryService


def _svc(tmp_path, runner=None):
    return FactoryService(tmp_path / "f",
                          agent_runner=runner or (lambda p, cwd, j, cancel=None: {"ok": True, "output": "x"}))


def _project(svc, pid="p1", **kw):
    svc.store.save_project({"id": pid, "name": pid, "repo": "", "baseBranch": "main", **kw})


def _ticket(svc, tid="t_100", pid="p1", **kw):
    svc.store.save_ticket({"id": tid, "project": pid, "title": kw.pop("title", "导出记录"),
                           "brief": "", "acceptance": [], "status": kw.pop("status", "queued"),
                           "stage": kw.pop("stage", "analysis"), "attempts": [],
                           "created_at": "2026-12-16T10:00:00+08:00", **kw})


def test_metrics_on_empty_project(tmp_path):
    """一张工单都没有时算指标，不能因为除以 0 崩。"""
    svc = _svc(tmp_path)
    _project(svc, "empty")
    m = svc.metrics("empty")
    assert m["tickets"] == 0
    assert m["attemptsPerTicket"] == 0


def test_wrong_typed_attempt_json_is_survivable(tmp_path):
    """attempt.json 里字段类型全写错，列表/详情/指标都不能崩。"""
    svc = _svc(tmp_path)
    _project(svc)
    _ticket(svc, "t_100", status="dev")
    d = svc.store.project_dir("p1") / "tickets" / "t_100" / "attempts" / "1"
    d.mkdir(parents=True)
    (d / "attempt.json").write_text(json.dumps({
        "attempt": "abc", "status": 123, "stage": [], "ci": "x", "changes": "y",
        "duration_sec": "很久", "artifact": {"a": 1}, "review": [],
    }), encoding="utf-8")
    projects = svc.list_projects()
    assert len(projects) == 1
    p = svc.get_project("p1")
    assert p["tickets"][0]["id"] == "t_100"
    svc.metrics("p1")
    assert svc.store.list_attempts("p1", "t_100")


def test_ticket_json_replaced_by_directory(tmp_path):
    """tickets/t_x.json 是个目录（或被写坏），列表不能整页崩。"""
    svc = _svc(tmp_path)
    _project(svc)
    _ticket(svc, "t_100")
    bad = svc.store.project_dir("p1") / "tickets" / "t_200.json"
    bad.mkdir(parents=True, exist_ok=True)
    projects = svc.list_projects()
    assert len(projects) == 1
    svc.get_project("p1")
    svc.metrics("p1")


def test_project_json_corrupted(tmp_path):
    """project.json 被写坏：列表跳过它，不要抛到接口层。"""
    svc = _svc(tmp_path)
    _project(svc)
    (svc.store.project_dir("p1") / "project.json").write_text("{坏掉了", encoding="utf-8")
    projects = svc.list_projects()
    assert all(p["id"] != "p1" for p in projects)


def test_300_tickets_list_is_fast(tmp_path):
    svc = _svc(tmp_path)
    _project(svc)
    for i in range(300):
        _ticket(svc, f"t_{i:04d}", title=f"第 {i} 单")
    t0 = time.time()
    svc.list_projects()
    assert time.time() - t0 < 5, "300 张单的列表不该卡住"


def test_start_on_merged_ticket_is_refused(tmp_path):
    svc = _svc(tmp_path)
    _project(svc)
    _ticket(svc, "t_100", status="merged")
    with pytest.raises(FactoryError) as e:
        svc.start_attempt("p1", "t_100", {}, actor="local")
    assert e.value.code in {"ticket_merged", "ticket_status", "ticket_closed"}


def test_merge_without_attempt_is_refused(tmp_path):
    svc = _svc(tmp_path)
    _project(svc)
    _ticket(svc, "t_100", status="queued")
    with pytest.raises(FactoryError) as e:
        svc.merge("p1", "t_100", actor="local")
    assert e.value.code


def test_approve_twice_second_is_clear_error(tmp_path):
    svc = _svc(tmp_path)
    _project(svc)
    _ticket(svc, "t_100", status="awaiting_gate", gate={"stage": "analysis"})
    svc.stage_gate("p1", "t_100", "approve", note="", actor="local")
    with pytest.raises(FactoryError) as e:
        svc.stage_gate("p1", "t_100", "approve", note="", actor="local")
    assert e.value.code == "gate_not_pending"


def test_cancel_on_idle_ticket_is_clear_error(tmp_path):
    svc = _svc(tmp_path)
    _project(svc)
    _ticket(svc, "t_100", status="queued")
    with pytest.raises(FactoryError) as e:
        svc.cancel_attempt("p1", "t_100", actor="local")
    assert e.value.code


def test_assistant_status_with_no_projects(tmp_path):
    svc = _svc(tmp_path)
    res = handle(svc, "现在什么状态")
    assert "一个项目都没有" in res["reply"]


def test_assistant_delete_project_with_running_ticket(tmp_path):
    """对话里要删一个正在跑的项目：先提示在跑，确认后也要给可读错误，不是崩。"""
    calls = []

    def runner(p, cwd, j, cancel=None):
        calls.append(1)
        time.sleep(0.6)
        return {"ok": True, "output": "# 分析\nok"}

    svc = _svc(tmp_path, runner)
    _project(svc)
    _ticket(svc, "t_100")
    svc.start_attempt("p1", "t_100", {}, actor="local")
    time.sleep(0.2)
    ask = handle(svc, "把 p1 这个项目删了")
    assert "确认删除" in ask["reply"] and "在跑" in ask["reply"]
    with pytest.raises(FactoryError) as e:
        handle(svc, "确认删除")
    assert e.value.code == "project_running"
    svc.cancel_attempt("p1", "t_100", actor="local")


def test_js_in_title_does_not_break_the_page(tmp_path):
    """标题里塞引号和反斜杠：能存能读，页面里的内联 onclick 只带 id，不带标题。"""
    svc = _svc(tmp_path)
    _project(svc)
    evil = "');alert(1);//\\"
    _ticket(svc, "t_100", title=evil)
    assert svc.store.load_ticket("p1", "t_100")["title"] == evil
    html = (__import__("pathlib").Path(__file__).resolve().parents[1]
            / "autoloop" / "templates" / "factory.html").read_text(encoding="utf-8")
    assert "delTicket('${esc(t.id)}','${esc(t.title)}')" not in html, "标题不能拼进内联 JS"
    assert "delProject('${esc(p.id)}','${esc(p.name" not in html, "项目名同上"


def test_junk_attempt_dir_does_not_break_metrics(tmp_path):
    """attempts 下面有乱命名的目录、缺 json，列表和指标都不该崩。"""
    svc = _svc(tmp_path)
    _project(svc)
    _ticket(svc, "t_100")
    base = svc.store.project_dir("p1") / "tickets" / "t_100" / "attempts"
    (base / "abc").mkdir(parents=True)
    (base / "abc" / "attempt.json").write_text("{}", encoding="utf-8")
    (base / "-1").mkdir(parents=True)
    svc.metrics("p1")
    svc.list_projects()


def test_concurrent_assistant_does_not_crash(tmp_path):
    """十条话同时进来：不能抛未捕获异常（Agent 抢资源也无所谓，回复要可读）。"""
    def runner(p, cwd, j, cancel=None):
        return {"ok": True, "output": '{"action":"status","reply":"查过了"}'}

    svc = _svc(tmp_path, runner)
    _project(svc)
    _ticket(svc, "t_100")
    errors, done = [], []

    def fire(i):
        try:
            done.append(handle(svc, f"第 {i} 次看状态", "p1"))
        except FactoryError as exc:
            errors.append(exc.code)

    ts = [threading.Thread(target=fire, args=(i,)) for i in range(10)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(done) + len(errors) == 10
    assert all(r.get("reply") for r in done)
