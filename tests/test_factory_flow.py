"""软件工厂的端到端流程：工单 → 分支 → 门禁 → 复核 → 合并。

这里用真 git 仓库和真 subprocess 门禁，只把 Agent 换成固定脚本，
所以验证的是流水线本身（状态迁移、分支、门禁判定、合并），不是模型能力。
"""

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


CHECK = {
    "id": "C1", "type": "command",
    "cmd": f'"{sys.executable}" -c "import pathlib,sys; sys.exit(0 if pathlib.Path(\'answer.txt\').read_text().strip()==\'42\' else 1)"',
    "target": "退出码 0",
}


def _runner_ok(seen: dict):
    def run(prompt: str, cwd: str, job_id: str) -> dict:
        seen["prompts"] = seen.get("prompts", []) + [prompt]
        if job_id.startswith("factory_review_"):
            return {"ok": True, "output": json.dumps({"verdict": "approve", "comments": ["门禁和改动一致"]})}
        Path(cwd, "answer.txt").write_text("42\n", encoding="utf-8")
        return {"ok": True, "output": "写了 answer.txt", "session": "s1"}
    return run


def _wait(svc: FactoryService, pid: str, tid: str, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        ticket = svc.get_ticket(pid, tid)["ticket"]
        if ticket["status"] not in {"implementing", "ci_running", "reviewing"}:
            return ticket
        time.sleep(0.2)
    raise AssertionError("工单在超时时间内没有结束")


def test_ticket_runs_through_pr_gate_review_and_merge(tmp_path: Path, repo: Path):
    seen: dict = {}
    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable,
                         agent_runner=_runner_ok(seen))
    svc.create_project({"id": "p1", "name": "demo", "repo": str(repo), "checks": [CHECK]})
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt",
                             "brief": "写一个内容为 42 的文件", "acceptance": ["answer.txt 内容为 42"]})
    svc.start_attempt("p1", "t1")
    ticket = _wait(svc, "p1", "t1")
    assert ticket["status"] == "ready_to_merge"

    attempts = svc.get_ticket("p1", "t1")["attempts"]
    attempt = attempts[0]
    assert attempt["changes"] == ["answer.txt"]
    assert attempt["ci"]["status"] == "pass"
    assert attempt["review"]["verdict"] == "approve"
    assert ticket["pr"]["branch"] == "factory/t1-1"
    # 分支真的在 git 里，且基线还没被改
    assert _git(repo, "branch", "--list", "factory/t1-1")
    assert not (repo / "answer.txt").exists()

    merged = svc.merge("p1", "t1")
    assert merged["ticket"]["status"] == "merged"
    assert (repo / "answer.txt").read_text(encoding="utf-8").strip() == "42"
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"


def test_gate_failure_sends_ticket_back_for_another_attempt(tmp_path: Path, repo: Path):
    calls = {"n": 0}

    def runner(prompt: str, cwd: str, job_id: str) -> dict:
        if job_id.startswith("factory_review_"):
            return {"ok": True, "output": json.dumps({"verdict": "approve", "comments": []})}
        calls["n"] += 1
        Path(cwd, "answer.txt").write_text("41\n" if calls["n"] == 1 else "42\n", encoding="utf-8")
        return {"ok": True, "output": "ok"}

    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable, agent_runner=runner)
    svc.create_project({"id": "p1", "repo": str(repo), "checks": [CHECK], "budget": 2,
                        "requireReview": False})
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt"})

    svc.start_attempt("p1", "t1")
    first = _wait(svc, "p1", "t1")
    assert first["status"] == "changes_requested"
    assert svc.get_ticket("p1", "t1")["attempts"][0]["ci"]["status"] == "fail"

    svc.start_attempt("p1", "t1")
    second = _wait(svc, "p1", "t1")
    assert second["status"] == "ready_to_merge"
    assert len(svc.get_ticket("p1", "t1")["attempts"]) == 2


def test_review_reject_blocks_without_marking_ready(tmp_path: Path, repo: Path):
    def runner(prompt: str, cwd: str, job_id: str) -> dict:
        if job_id.startswith("factory_review_"):
            return {"ok": True, "output": "复核觉得不行，没有 JSON"}
        Path(cwd, "answer.txt").write_text("42\n", encoding="utf-8")
        return {"ok": True, "output": "ok"}

    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable, agent_runner=runner)
    svc.create_project({"id": "p1", "repo": str(repo), "checks": [CHECK], "budget": 1})
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt"})
    svc.start_attempt("p1", "t1")
    ticket = _wait(svc, "p1", "t1")
    assert ticket["status"] == "changes_requested"
    assert svc.get_ticket("p1", "t1")["attempts"][0]["review"]["verdict"] == "request_changes"
    with pytest.raises(ValueError):
        svc.merge("p1", "t1")
    # 预算用尽后再跑会被拦
    with pytest.raises(ValueError):
        svc.start_attempt("p1", "t1")


def test_dirty_worktree_is_refused_instead_of_overwritten(tmp_path: Path, repo: Path):
    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable, agent_runner=_runner_ok({}))
    svc.create_project({"id": "p1", "repo": str(repo), "checks": [CHECK]})
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt"})
    (repo / "README.md").write_text("dirty\n", encoding="utf-8")
    svc.start_attempt("p1", "t1")
    ticket = _wait(svc, "p1", "t1")
    assert ticket["status"] == "blocked"
    assert "未提交改动" in ticket["blocked"]
    assert (repo / "README.md").read_text(encoding="utf-8") == "dirty\n"


def test_project_requires_real_git_repo(tmp_path: Path):
    svc = FactoryService(tmp_path / "factory")
    with pytest.raises(ValueError):
        svc.create_project({"id": "p1", "repo": str(tmp_path / "nope")})
