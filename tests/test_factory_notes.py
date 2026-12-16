from __future__ import annotations
import pytest
from autoloop.factory.service import FactoryError, FactoryService


def _svc(root):
    svc = FactoryService(root, agent_runner=lambda *a, **k: {"ok": True})
    svc.store.save_project({"id": "p1", "name": "演示", "repo": "", "baseBranch": "main", "budget": 10})
    svc.store.save_ticket({"id": "t1", "project": "p1", "title": "补需求点", "brief": "原说明",
                           "acceptance": ["a"], "status": "awaiting_gate", "stage": "analysis",
                           "attempt": 1, "attempts": [1], "gate": {"stage": "analysis", "status": "pending"},
                           "author": "local", "created_at": "2026-12-16T10:00:00+08:00"})
    return svc


def test_add_note_appends_and_reopens_gate(tmp_path):
    svc = _svc(tmp_path / "f")
    res = svc.add_note("p1", "t1", {"text": "还要支持批量导入"}, actor="local")
    assert res["ticket"]["status"] == "queued", "补需求后要收回闸门"
    assert res["ticket"]["gate"] == {}
    assert svc.store.load_ticket("p1", "t1")["addendum"][0]["text"] == "还要支持批量导入"


def test_add_note_goes_into_prompt(tmp_path):
    svc = _svc(tmp_path / "f")
    t = svc.store.load_ticket("p1", "t1")
    svc.add_note("p1", "t1", {"text": "还要支持批量导入"})
    t = svc.store.load_ticket("p1", "t1")
    project = svc.store.load_project("p1")
    assert "还要支持批量导入" in svc._doc_prompt(t, project, "analysis", 2)
    assert "还要支持批量导入" in svc._impl_prompt(t, project, 2)


def test_add_note_rejects_empty(tmp_path):
    svc = _svc(tmp_path / "f")
    with pytest.raises(FactoryError) as e:
        svc.add_note("p1", "t1", {"text": "  "})
    assert e.value.code == "note_empty"
