from __future__ import annotations

import time

import pytest

from autoloop.factory.assistant import _title_and_brief, detect, handle, prompt_templates
from autoloop.factory.service import FactoryError, FactoryService


def _svc(tmp_path, runner=None):
    svc = FactoryService(tmp_path / "f", agent_runner=runner or (lambda prompt, cwd, job_id, cancel=None: {"ok": True, "output": "# 需求分析\n- x"}))
    svc.store.save_project({"id": "p1", "name": "演示项目", "repo": "", "baseBranch": "main", "budget": 3})
    svc.store.save_ticket({"id": "t_100", "project": "p1", "title": "导出对话记录", "brief": "b",
                           "acceptance": ["a"], "status": "awaiting_gate", "stage": "analysis",
                           "attempt": 1, "attempts": [1], "gate": {"stage": "analysis"},
                           "created_at": "2026-12-16T10:00:00+08:00"})
    return svc


@pytest.mark.parametrize("text,act", [
    ("停掉正在跑的那单", "cancel"),
    ("现在有哪些在跑、哪些卡住了", "status"),
    ("给导出功能建个工单，要求能选时间范围", "create"),
    ("把卡住的那单再跑一轮", "run"),
    ("通过这单的需求分析，进方案设计", "approve"),
    ("把这单打回需求分析，理由：边界没写清", "reject"),
    ("同步一下 gitee 上的 issue", "issues_sync"),
    ("暂停自动推进", "pause"),
    ("恢复自动推进", "resume"),
])
def test_detect_actions(text, act):
    assert detect(text) == act


def test_detect_unknown():
    assert detect("今天天气怎么样") == ""


def test_title_and_brief():
    title, brief, acc = _title_and_brief("给导出功能建个工单：加上时间范围，要求能选起止日期")
    assert title == "导出功能"
    assert "时间范围" in brief
    assert any("时间" in a or "日期" in a for a in acc)


def test_status_answer(tmp_path):
    svc = _svc(tmp_path)
    res = handle(svc, "现在有哪些在跑、哪些卡住了")
    assert "共 1 单" in res["reply"]
    assert "待你复核 1" in res["reply"]


def test_unknown_gets_examples(tmp_path):
    svc = _svc(tmp_path)
    with pytest.raises(FactoryError) as e:
        handle(svc, "今天天气怎么样")
    assert e.value.code == "not_understood"
    assert "建个工单" in e.value.hint


def test_budget_command_explains_removal(tmp_path):
    svc = _svc(tmp_path)
    res = handle(svc, "演示项目预算改成10")
    assert "预算限制已经去掉" in res["reply"]
    assert svc.store.load_project("p1")["budget"] == 3, "不该再改项目字段"


@pytest.mark.parametrize("text,act", [
    ("不通过这单的需求分析，退回重做", "reject"),
    ("别合并，先等等", ""),
    ("先不合并", ""),
    ("别停，继续跑", "run"),
    ("不要终止这一轮", ""),
])
def test_negated_phrases_are_not_inverted(text, act):
    assert detect(text) == act


def test_create_does_not_autostart(tmp_path):
    svc = _svc(tmp_path)
    res = handle(svc, "给导出功能建个工单，要求能选时间范围")
    tid = res["ticket"]
    t = svc.store.load_ticket("p1", tid)
    assert t["title"] and "导出功能" in t["title"]
    # 建单跟页面一致：只建不跑，开工要人再说一句
    assert t["status"] == "queued"
    assert t["attempts"] == []
    assert "还没开工" in res["reply"]


def test_prompt_templates_are_actionable():
    chips = prompt_templates()
    assert len(chips) >= 6
    for c in chips:
        assert c["label"] and c["text"]
        assert detect(c["text"]), f"快捷提示词「{c['label']}」认不出动作：{c['text']}"

