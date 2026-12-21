"""会话要能真干活：不是每一步都回来问，而是一次把事做完。

历史坑：会话只会「认工厂动作」，用户说「把这个 bug 修了」它只能回一句「还没开工」，
一轮一个动作，永远干不完一件事。现在多了一条 task 通道：把整件事交给 Agent，
在项目仓库里自己读、自己改、自己验，最后交一段总结。约束交回 Agent 自己的执行循环。
"""
from __future__ import annotations

import json

import pytest

from autoloop.factory import assistant as A
from autoloop.factory.service import FactoryError, FactoryService


def _svc(tmp_path, monkeypatch, plan=None, output="做完了：改了 a.py，跑了一次测试通过。",
         ok=True, repo=""):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path / "home"))
    A._PENDING.clear()
    seen: dict = {}

    def runner(prompt, cwd, job_id, cancel=None):
        seen["prompt"] = prompt
        seen["cwd"] = cwd
        seen["job"] = job_id
        # 第一次是「认这句话要干什么」，回计划 JSON；之后的调用才是真干活，回总结文本
        first = "plan" not in seen
        seen["plan"] = True
        if plan is not None and first:
            return {"ok": True, "output": json.dumps(plan, ensure_ascii=False)}
        return {"ok": ok, "output": output, "error": "" if ok else "agent crashed"}

    svc = FactoryService(tmp_path / "f", agent_runner=runner)
    svc.store.save_project({"id": "p1", "name": "演示项目", "repo": repo,
                            "baseBranch": "main", "budget": 3})
    return svc, seen


def test_prompt_tells_agent_to_do_the_work_not_step_by_step():
    p = A._prompt("把这个 bug 修了", "（现场）")
    assert "task" in p
    assert "改代码、修 bug" in p or "改代码" in p
    assert "拆成一串动作" in p, "要明确禁止把一件事拆成很多轮"
    assert "最多 4 步" in p


def test_task_prompt_asks_for_finish_and_summary():
    p = A._task_prompt("修一下导出报错", "（现场）", cwd=r"C:\repo")
    assert "一次把这件事做完" in p
    assert "不要只解释计划" in p or "停下来" in p
    assert "动了哪些文件" in p
    assert "不许写成做完了" in p


def test_handle_task_runs_in_project_repo(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    svc, seen = _svc(tmp_path, monkeypatch, repo=str(repo),
                     plan={"action": "task", "brief": "修导出报错", "reply": "我去看代码。"})
    res = A.handle(svc, "把导出按钮的报错修了", pid="p1", use_agent=True)
    assert res["reply"].startswith("做完了：改了 a.py"), "Agent 的总结要原样交给用户"
    assert [a.get("op") for a in res["actions"]] == ["task"]
    assert seen["cwd"] == str(repo), "真干活要在项目仓库里，不是在临时目录"
    assert seen["job"].startswith("task-")
    # 干活的提示词不是「只输出 JSON」那一套
    assert "JSON" not in A._task_prompt("x", "y")
    assert (tmp_path / "home" / "workspace").exists() is False


def test_task_without_repo_uses_workspace_dir(tmp_path, monkeypatch):
    svc, seen = _svc(tmp_path, monkeypatch,
                     plan={"action": "task", "brief": "整理数据", "reply": "我来。"})
    A.handle(svc, "把这份数据整理一下", pid="p1", use_agent=True)
    assert seen["cwd"].endswith("workspace")
    assert (tmp_path / "home" / "workspace").is_dir()


def test_task_failure_is_reported(tmp_path, monkeypatch):
    svc, _ = _svc(tmp_path, monkeypatch,
                  plan={"action": "task", "brief": "x", "reply": "我来。"}, ok=False)
    with pytest.raises(FactoryError) as e:
        A.handle(svc, "把这件事做了", pid="p1", use_agent=True)
    assert e.value.code == "agent_failed"


def test_task_unknown_agent(tmp_path, monkeypatch):
    svc, _ = _svc(tmp_path, monkeypatch,
                  plan={"action": "task", "brief": "x", "reply": "我来。"})
    with pytest.raises(FactoryError) as e:
        A.handle(svc, "把这件事做了", pid="p1", use_agent=True, agent="nope")
    assert e.value.code == "agent_unknown"


def test_task_output_not_parsed_as_json(tmp_path, monkeypatch):
    """干活回来的是人话/日志，不是计划 JSON：别去解析它，原样给用户。"""
    svc, _ = _svc(tmp_path, monkeypatch,
                  plan={"action": "task", "brief": "x", "reply": "我来。"},
                  output="1. 改了 a.py\n2. pytest 通过 12 条")
    res = A.handle(svc, "把这件事做了", pid="p1", use_agent=True)
    assert "pytest 通过 12 条" in res["reply"]
    assert res.get("_via") == "agent"
