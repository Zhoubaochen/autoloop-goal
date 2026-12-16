"""多人规则：actor、他人复核（可选）、七条合并预检。

这里只验证规则本身（谁能合、批准什么时候失效、重叠怎么拦），
Agent 与门禁都沿用 test_factory_flow 的假 runner。
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from autoloop.factory.service import FactoryError, FactoryService

CHECK = {
    "id": "C1", "type": "command",
    "cmd": f'"{sys.executable}" -c "import pathlib,sys; sys.exit(0 if pathlib.Path(\'answer.txt\').read_text().strip()==\'42\' else 1)"',
    "target": "退出码 0",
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


DOC = "- 需求：产出 answer.txt，内容 42\n- 验收：文件里只有 42\n"


def _runner(value: str = "42"):
    def run(prompt: str, cwd: str, job_id: str) -> dict:
        if job_id.startswith("factory_review_"):
            return {"ok": True, "output": json.dumps({"verdict": "approve", "comments": []})}
        if "_analysis_" in job_id or "_design_" in job_id:
            return {"ok": True, "output": DOC}
        Path(cwd, "answer.txt").write_text(value + "\n", encoding="utf-8")
        return {"ok": True, "output": "ok"}
    return run


def _wait(svc: FactoryService, pid: str, tid: str, timeout: float = 90.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        ticket = svc.get_ticket(pid, tid)["ticket"]
        if ticket["status"] not in {"implementing", "ci_running", "reviewing", "queued"}:
            return ticket
        time.sleep(0.2)
    raise AssertionError("工单在超时时间内没有结束")


def _svc(tmp_path: Path, runner=None) -> FactoryService:
    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable,
                         agent_runner=runner or _runner())
    svc.save_users([
        {"id": "alice", "name": "Alice", "role": "owner"},
        {"id": "bob", "name": "Bob", "role": "member"},
        {"id": "carol", "name": "Carol", "role": "member"},
    ])
    return svc


def _ready(svc: FactoryService, pid: str, tid: str) -> dict:
    """跑到 ready_to_merge：分析/设计两个闸门按「他人复核通过」放行。"""
    svc.start_attempt(pid, tid, actor="alice")
    ticket = _wait(svc, pid, tid)
    while ticket["status"] == "awaiting_gate":
        svc.stage_gate(pid, tid, "approve", note="规则测试放行", actor="bob")
        ticket = _wait(svc, pid, tid)
    assert ticket["status"] == "ready_to_merge", ticket
    return ticket


def test_author_cannot_approve_own_ticket(tmp_path: Path, repo: Path):
    svc = _svc(tmp_path)
    svc.create_project({"id": "p1", "repo": str(repo), "checks": [CHECK],
                        "requireReview": False, "requireHumanReview": True}, actor="alice")
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt"}, actor="alice")
    _ready(svc, "p1", "t1")

    with pytest.raises(FactoryError) as exc:
        svc.human_review("p1", "t1", "approve", actor="alice")
    assert exc.value.code == "approval_by_author"


def test_human_review_gate_and_merge_permission(tmp_path: Path, repo: Path):
    svc = _svc(tmp_path)
    svc.create_project({"id": "p1", "repo": str(repo), "checks": [CHECK],
                        "requireReview": False, "requireHumanReview": True}, actor="alice")
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt"}, actor="alice")
    _ready(svc, "p1", "t1")

    # 没人批准：作者不能合
    with pytest.raises(FactoryError) as exc:
        svc.merge("p1", "t1", actor="alice")
    assert exc.value.code == "merge_need_review"

    svc.human_review("p1", "t1", "approve", actor="bob")
    rows = {r["key"]: r for r in svc.prechecks("p1", "t1", "alice")}
    assert rows["human_review"]["ok"] and not rows["human_review"]["skip"]
    assert "Bob" in rows["human_review"]["value"]

    # 复核人不是作者也不是 owner：批准了也不能自己合
    with pytest.raises(FactoryError) as exc:
        svc.merge("p1", "t1", actor="bob")
    assert exc.value.code == "merge_not_author"

    merged = svc.merge("p1", "t1", actor="alice")
    assert merged["ticket"]["status"] == "merged"
    assert merged["ticket"]["merge"]["by"] == "alice"
    assert merged["ticket"]["merge"]["head_sha"] == merged["ticket"]["pr"]["head_sha"]


def test_approval_expires_after_new_round(tmp_path: Path, repo: Path):
    rounds = {"dev": 0}

    def runner(prompt: str, cwd: str, job_id: str) -> dict:
        if job_id.startswith("factory_review_"):
            return {"ok": True, "output": json.dumps({"verdict": "approve", "comments": []})}
        if "_analysis_" in job_id or "_design_" in job_id:
            return {"ok": True, "output": DOC}
        rounds["dev"] += 1
        Path(cwd, "answer.txt").write_text("42\n", encoding="utf-8")
        if rounds["dev"] > 1:
            # 第二轮开发顺手补一份说明：换出一个新的 head_sha
            Path(cwd, "note.txt").write_text("第二轮补的说明\n", encoding="utf-8")
        return {"ok": True, "output": "ok"}

    svc = _svc(tmp_path, runner)
    svc.create_project({"id": "p1", "repo": str(repo), "checks": [CHECK], "budget": 10,
                        "requireReview": False, "requireHumanReview": True}, actor="alice")
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt"}, actor="alice")
    first = _ready(svc, "p1", "t1")
    svc.human_review("p1", "t1", "approve", actor="bob")

    # 再跑一轮，head_sha 变了，旧批准自动失效
    svc.start_attempt("p1", "t1", actor="alice")
    ticket = _wait(svc, "p1", "t1")
    while ticket["status"] == "awaiting_gate":
        svc.stage_gate("p1", "t1", "approve", note="重跑后放行", actor="bob")
        ticket = _wait(svc, "p1", "t1")
    assert ticket["status"] == "ready_to_merge"
    assert ticket["pr"]["head_sha"] != first["pr"]["head_sha"]
    rows = {r["key"]: r for r in svc.prechecks("p1", "t1", "alice")}
    assert rows["human_review"]["code"] == "approval_stale"

    with pytest.raises(FactoryError) as exc:
        svc.merge("p1", "t1", actor="alice")
    assert exc.value.code == "approval_stale"

    # 换成「不要求他人复核」后，同一轮可以直接合
    svc.update_project("p1", {"requireHumanReview": False})
    assert svc.merge("p1", "t1", actor="alice")["ticket"]["status"] == "merged"


def test_overlapping_unmerged_tickets_are_blocked(tmp_path: Path, repo: Path):
    svc = _svc(tmp_path)
    svc.create_project({"id": "p1", "repo": str(repo), "checks": [CHECK],
                        "requireReview": False}, actor="alice")
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt"}, actor="alice")
    svc.create_ticket("p1", {"id": "t2", "title": "再产出一份 answer.txt"}, actor="alice")

    _ready(svc, "p1", "t1")
    _ready(svc, "p1", "t2")

    # 后建的那条被更早的挡住，不会互锁
    rows = {r["key"]: r for r in svc.prechecks("p1", "t2", "alice")}
    assert rows["overlap"]["ok"] is False
    assert rows["overlap"]["code"] == "files_overlap"
    with pytest.raises(FactoryError) as exc:
        svc.merge("p1", "t2", actor="alice")
    assert exc.value.code == "files_overlap"

    # 先建的那条能合
    assert svc.merge("p1", "t1", actor="alice")["ticket"]["status"] == "merged"
    rows = {r["key"]: r for r in svc.prechecks("p1", "t2", "alice")}
    assert rows["overlap"]["ok"] is True
    # 基线前进了，但这一轮的基线还是它的祖先：合并会把新基线一起带进来，不拦
    assert rows["base"]["ok"] is True
