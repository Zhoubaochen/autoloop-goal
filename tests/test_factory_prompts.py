"""发给 Agent 的提示词要留证：落盘、可按轮次回看、字段够排查。"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from autoloop.factory.service import FactoryService


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t.t", *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr or proc.stdout)
    return proc.stdout.strip()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-b", "main")
    (path / "README.md").write_text("demo\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "init")
    return path


CHECK = {"id": "C1", "type": "command", "cmd": "exit 0", "target": "exit0"}
DOC = "- 需求：产出 notes.md，写清楚要做什么\n"


def _runner(seen: dict):
    def run(prompt: str, cwd: str, job_id: str) -> dict:
        seen.setdefault("prompts", []).append((job_id, prompt))
        if "_analysis_" in job_id or "_design_" in job_id:
            return {"ok": True, "output": DOC}
        if job_id.startswith("factory_review_"):
            return {"ok": True, "output": json.dumps({"verdict": "approve", "comments": ["ok"]})}
        return {"ok": True, "output": "done", "session": "s1"}
    return run


def _wait(svc: FactoryService, pid: str, tid: str, timeout: float = 90.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        ticket = svc.get_ticket(pid, tid)["ticket"]
        if ticket["status"] not in {"implementing", "ci_running", "reviewing", "queued"}:
            return ticket
        time.sleep(0.2)
    raise AssertionError("工单在超时时间内没有结束")


def test_prompt_is_saved_and_readable(tmp_path: Path, repo: Path):
    seen: dict = {}
    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable,
                         agent_runner=_runner(seen))
    svc.create_project({"id": "p1", "name": "demo", "repo": str(repo), "checks": [CHECK],
                        "workCopy": False})
    svc.create_ticket("p1", {"id": "t1", "title": "写文档", "brief": "随便写点",
                             "acceptance": ["notes.md 存在"]})
    svc.start_attempt("p1", "t1")
    ticket = _wait(svc, "p1", "t1")
    assert ticket["stage"] == "analysis"

    payload = svc.ticket_prompts("p1", "t1")
    rounds = payload["prompts"]
    assert [r["attempt"] for r in rounds] == [1]
    items = rounds[0]["items"]
    assert [i["label"] for i in items] == ["analysis"]
    item = items[0]
    # 内容必须是实际发出去的那份，不是事后重新拼的
    assert item["text"] == seen["prompts"][0][1]
    assert item["chars"] == len(item["text"])
    assert item["cwd"] == str(repo)
    assert item["at"]

    # 只看某一轮
    assert svc.ticket_prompts("p1", "t1", 1)["prompts"][0]["items"][0]["label"] == "analysis"
    assert svc.ticket_prompts("p1", "t1", 9)["prompts"] == []


def test_old_rounds_without_prompt_do_not_break(tmp_path: Path, repo: Path):
    seen: dict = {}
    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable,
                         agent_runner=_runner(seen))
    svc.create_project({"id": "p1", "name": "demo", "repo": str(repo), "checks": [CHECK],
                        "workCopy": False})
    svc.create_ticket("p1", {"id": "t1", "title": "写文档", "brief": "随便写点",
                             "acceptance": ["notes.md 存在"]})
    # 老轮次：没有 prompts 目录，接口要返回空列表而不是报错
    svc.store.write_text(svc.store.attempt_dir("p1", "t1", 1) / "attempt.json",
                         json.dumps({"attempt": 1, "stage": "analysis"}))
    assert svc.ticket_prompts("p1", "t1")["prompts"] == []
