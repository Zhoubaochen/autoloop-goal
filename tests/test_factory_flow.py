"""软件工厂的端到端流程：需求分析 → 方案设计 → 开发 → 测试 → 合并。

这里用真 git 仓库和真 subprocess 门禁，只把 Agent 换成固定脚本，
所以验证的是流水线本身（阶段迁移、人工闸门、分支、门禁判定、合并），不是模型能力。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from autoloop.factory.service import FactoryService

DOC = {
    "analysis": (
        "# 需求分析\n## 要做什么\n写一个内容为 42 的 answer.txt\n## 不做什么\n不改 README\n"
        "## 影响面\nanswer.txt（新建）\n## 验收怎么落地\nC1 读文件内容\n## 风险与待澄清\n无"
    ),
    "design": (
        "# 方案设计\n## 改动清单\nanswer.txt — 写入 42\n## 关键实现\n直接写文件\n"
        "## 接口与数据变化\n无\n## 测试点\nanswer.txt 内容 == 42\n## 风险与回滚\n删掉文件"
    ),
}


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

STAGE_RE = re.compile(r"_(analysis|design)_\d+$")


def _runner_ok(seen: dict):
    def run(prompt: str, cwd: str, job_id: str) -> dict:
        seen["prompts"] = seen.get("prompts", []) + [prompt]
        doc = STAGE_RE.search(job_id)
        if doc:
            return {"ok": True, "output": DOC[doc.group(1)]}
        if job_id.startswith("factory_review_"):
            return {"ok": True, "output": json.dumps({"verdict": "approve", "comments": ["门禁和改动一致"]})}
        Path(cwd, "answer.txt").write_text("42\n", encoding="utf-8")
        return {"ok": True, "output": "写了 answer.txt", "session": "s1"}
    return run


def _wait(svc: FactoryService, pid: str, tid: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        ticket = svc.get_ticket(pid, tid)["ticket"]
        if ticket["status"] not in {"implementing", "ci_running", "reviewing"}:
            return ticket
        time.sleep(0.2)
    raise AssertionError("工单在超时时间内没有结束")


def _drive(svc: FactoryService, pid: str, tid: str, note: str = "通过",
           approve: bool = True, max_steps: int = 10) -> dict:
    """跑流水线：遇到人工闸门就点通过，直到停在 ready_to_merge / merged / 失败。"""
    svc.start_attempt(pid, tid)
    for _ in range(max_steps):
        ticket = _wait(svc, pid, tid)
        if ticket["status"] == "awaiting_gate":
            svc.stage_gate(pid, tid, "approve" if approve else "reject", note=note)
            if not approve:
                return svc.get_ticket(pid, tid)["ticket"]
            continue
        if ticket["status"] == "queued":
            time.sleep(0.3)
            continue
        return ticket
    raise AssertionError("流水线没在限定步数内结束")


def test_pipeline_runs_all_stages_and_merges(tmp_path: Path, repo: Path):
    seen: dict = {}
    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable,
                         agent_runner=_runner_ok(seen))
    svc.create_project({"id": "p1", "name": "demo", "repo": str(repo), "checks": [CHECK]})
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt",
                             "brief": "写一个内容为 42 的文件", "acceptance": ["answer.txt 内容为 42"]})

    ticket = _drive(svc, "p1", "t1")
    assert ticket["status"] == "ready_to_merge"
    assert ticket["stage"] == "merge"

    attempts = svc.get_ticket("p1", "t1")["attempts"]
    assert [a["stage"] for a in attempts] == ["analysis", "design", "dev", "test"]
    # 文档阶段只出文档，不落代码提交
    assert attempts[0]["changes"] == [] and "需求分析" in attempts[0]["artifact"]
    assert attempts[1]["changes"] == [] and "方案设计" in attempts[1]["artifact"]
    # 开发段产出提交，测试段在同一个提交上跑门禁
    assert attempts[2]["changes"] == ["answer.txt"]
    assert attempts[3]["ci"]["status"] == "pass"
    assert attempts[3]["commit"] == attempts[2]["commit"]
    assert attempts[2]["review"]["verdict"] == "approve"
    assert ticket["pr"]["branch"] == "factory/t1-3"
    assert _git(repo, "branch", "--list", "factory/t1-3")
    assert not (repo / "answer.txt").exists()

    merged = svc.merge("p1", "t1")
    assert merged["ticket"]["status"] == "merged"
    assert (repo / "answer.txt").read_text(encoding="utf-8").strip() == "42"
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"


def test_gate_blocks_next_stage_until_human_approves(tmp_path: Path, repo: Path):
    seen: dict = {}
    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable,
                         agent_runner=_runner_ok(seen))
    svc.create_project({"id": "p1", "repo": str(repo), "checks": [CHECK]})
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt"})

    svc.start_attempt("p1", "t1")
    ticket = _wait(svc, "p1", "t1")
    assert ticket["status"] == "awaiting_gate"
    assert ticket["stage"] == "analysis"
    assert ticket["gate"]["stage"] == "analysis"
    assert "需求分析" in svc.get_ticket("p1", "t1")["attempts"][0]["artifact"]
    # 闸门没点之前不许往下跑
    with pytest.raises(ValueError):
        svc.start_attempt("p1", "t1")
    # 也不许合并
    with pytest.raises(ValueError):
        svc.merge("p1", "t1")

    svc.stage_gate("p1", "t1", "approve")
    ticket = _wait(svc, "p1", "t1")
    assert ticket["stage"] == "design"
    assert ticket["status"] == "awaiting_gate"
    assert svc.get_ticket("p1", "t1")["attempts"][1]["stage"] == "design"


def test_gate_reject_reruns_same_stage_with_reason(tmp_path: Path, repo: Path):
    seen: dict = {}
    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable,
                         agent_runner=_runner_ok(seen))
    svc.create_project({"id": "p1", "repo": str(repo), "checks": [CHECK]})
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt"})

    svc.start_attempt("p1", "t1")
    _wait(svc, "p1", "t1")
    with pytest.raises(ValueError):
        svc.stage_gate("p1", "t1", "reject", note="")

    ticket = svc.stage_gate("p1", "t1", "reject", note="影响面漏了 README")["ticket"]
    assert ticket["status"] == "queued"
    assert ticket["stage"] == "analysis"  # 退回不换阶段，重做这一阶段

    svc.start_attempt("p1", "t1")
    ticket = _wait(svc, "p1", "t1")
    assert ticket["status"] == "awaiting_gate"
    prompts = seen["prompts"]
    assert "影响面漏了 README" in prompts[-1]
    assert len(svc.get_ticket("p1", "t1")["attempts"]) == 2


def test_test_stage_failure_sends_back_to_dev(tmp_path: Path, repo: Path):
    calls = {"n": 0}

    def runner(prompt: str, cwd: str, job_id: str) -> dict:
        doc = STAGE_RE.search(job_id)
        if doc:
            return {"ok": True, "output": DOC[doc.group(1)]}
        if job_id.startswith("factory_review_"):
            return {"ok": True, "output": json.dumps({"verdict": "approve", "comments": []})}
        calls["n"] += 1
        Path(cwd, "answer.txt").write_text("41\n" if calls["n"] <= 1 else "42\n",
                                           encoding="utf-8")
        return {"ok": True, "output": "ok"}

    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable, agent_runner=runner)
    svc.create_project({"id": "p1", "repo": str(repo), "checks": [CHECK],
                        "requireReview": False})
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt"})

    ticket = _drive(svc, "p1", "t1")
    assert ticket["stage"] == "dev"
    assert ticket["status"] == "changes_requested"
    assert svc.get_ticket("p1", "t1")["attempts"][-1]["ci"]["status"] == "fail"

    ticket = _drive(svc, "p1", "t1")
    assert ticket["status"] == "ready_to_merge"
    stages = [a["stage"] for a in svc.get_ticket("p1", "t1")["attempts"]]
    assert stages == ["analysis", "design", "dev", "test", "dev", "test"]


def test_review_reject_blocks_without_marking_ready(tmp_path: Path, repo: Path):
    def runner(prompt: str, cwd: str, job_id: str) -> dict:
        doc = STAGE_RE.search(job_id)
        if doc:
            return {"ok": True, "output": DOC[doc.group(1)]}
        if job_id.startswith("factory_review_"):
            return {"ok": True, "output": "复核觉得不行，没有 JSON"}
        Path(cwd, "answer.txt").write_text("42\n", encoding="utf-8")
        return {"ok": True, "output": "ok"}

    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable, agent_runner=runner)
    svc.create_project({"id": "p1", "repo": str(repo), "checks": [CHECK]})
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt"})
    ticket = _drive(svc, "p1", "t1")
    assert ticket["status"] == "changes_requested"
    dev = [a for a in svc.get_ticket("p1", "t1")["attempts"] if a["stage"] == "dev"][0]
    assert dev["review"]["verdict"] == "request_changes"
    with pytest.raises(ValueError):
        svc.merge("p1", "t1")


def test_dirty_worktree_is_refused_instead_of_overwritten(tmp_path: Path, repo: Path):
    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable,
                         agent_runner=_runner_ok({}))
    svc.create_project({"id": "p1", "repo": str(repo), "checks": [CHECK]})
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt"})
    (repo / "README.md").write_text("dirty\n", encoding="utf-8")
    # 文档阶段只读，脏工作区不影响分析与设计
    svc.start_attempt("p1", "t1")
    ticket = _wait(svc, "p1", "t1")
    assert ticket["status"] == "awaiting_gate"
    svc.stage_gate("p1", "t1", "approve")
    _wait(svc, "p1", "t1")
    svc.stage_gate("p1", "t1", "approve")
    ticket = _wait(svc, "p1", "t1")
    assert ticket["status"] == "blocked"
    assert "未提交改动" in ticket["blocked"]
    assert (repo / "README.md").read_text(encoding="utf-8") == "dirty\n"


def test_project_requires_real_git_repo(tmp_path: Path):
    svc = FactoryService(tmp_path / "factory")
    with pytest.raises(ValueError):
        svc.create_project({"id": "p1", "repo": str(tmp_path / "nope")})
