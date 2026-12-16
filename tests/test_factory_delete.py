"""删项目 / 删工单：磁盘上真的清掉，正在跑的要拦住。"""

from __future__ import annotations

from pathlib import Path

import pytest

from autoloop.factory.service import FactoryError, FactoryService


def _svc(tmp_path: Path) -> FactoryService:
    svc = FactoryService(tmp_path / "f", agent_runner=lambda prompt, cwd, job_id, cancel=None:
                         {"ok": True, "output": "# 需求分析\n- x"})
    svc.store.save_project({"id": "p1", "name": "演示项目", "repo": "", "baseBranch": "main"})
    svc.store.save_ticket({"id": "t_1", "project": "p1", "title": "第一单", "brief": "b",
                           "acceptance": ["a"], "status": "blocked", "stage": "dev",
                           "attempt": 1, "attempts": [1], "created_at": "2026-12-16T10:00:00+08:00"})
    svc.store.save_ticket({"id": "t_2", "project": "p1", "title": "第二单", "brief": "b",
                           "acceptance": ["a"], "status": "queued", "stage": "analysis",
                           "attempt": 0, "attempts": [], "created_at": "2026-12-16T11:00:00+08:00"})
    svc.store.save_attempt("p1", "t_1", 1, {"attempt": 1, "stage": "dev", "ok": True})
    return svc


def test_delete_ticket_removes_json_and_rounds(tmp_path):
    svc = _svc(tmp_path)
    svc.delete_ticket("p1", "t_1")
    assert svc.store.load_ticket("p1", "t_1") is None
    assert not (svc.store.project_dir("p1") / "tickets" / "t_1").exists(), "轮次记录也要一起删"
    assert svc.store.load_ticket("p1", "t_2") is not None, "别把别的工单连坐"
    assert [t["id"] for t in svc.store.list_tickets("p1")] == ["t_2"]


def test_delete_missing_ticket_is_404(tmp_path):
    svc = _svc(tmp_path)
    with pytest.raises(FactoryError) as e:
        svc.delete_ticket("p1", "t_404")
    assert e.value.code == "ticket_missing"


def test_delete_ticket_while_running_is_refused(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    monkeypatch.setattr(svc, "_live", lambda pid, tid: tid == "t_1")
    with pytest.raises(FactoryError) as e:
        svc.delete_ticket("p1", "t_1")
    assert e.value.code == "ticket_running"
    assert "强制终止" in e.value.hint
    assert svc.store.load_ticket("p1", "t_1") is not None


def test_delete_project_removes_whole_folder(tmp_path):
    svc = _svc(tmp_path)
    res = svc.delete_project("p1")
    assert res["tickets"] == 2
    assert not svc.store.project_dir("p1").exists()
    assert svc.store.list_projects() == []


def test_delete_project_while_running_is_refused(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    monkeypatch.setattr(svc, "_live", lambda pid, tid: True)
    with pytest.raises(FactoryError) as e:
        svc.delete_project("p1")
    assert e.value.code == "project_running"
    assert "t_1" in e.value.hint
    assert svc.store.project_dir("p1").exists()
