"""软件工厂的端到端流程：工单 → 五段流水线 → 门禁 → 复核 → 合并。

这里用真 git 仓库和真 subprocess 门禁，只把 Agent 换成固定脚本，
所以验证的是流水线本身（阶段迁移、分支、门禁判定、暂停与打回、合并），
不是模型能力。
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

DOC = "- 需求：产出 answer.txt，内容 42\n- 验收：文件里只有 42\n"


def _runner(seen: dict | None = None, values: list[str] | None = None,
            review: str = "approve"):
    """按 job_id 区分阶段：文档段给 Markdown，开发段写文件，复核段给 JSON。"""
    seen = seen if seen is not None else {}
    seen["prompts"] = []
    seen["stages"] = []
    queue = list(values or [])

    def run(prompt: str, cwd: str, job_id: str) -> dict:
        seen["prompts"].append(prompt)
        if job_id.startswith("factory_review_"):
            if review == "garbage":
                return {"ok": True, "output": "复核觉得不行，没有 JSON"}
            return {"ok": True, "output": json.dumps({"verdict": "approve", "comments": ["门禁和改动一致"]})}
        if "_cases_" in job_id:
            # 测试段先出用例清单，等人复核
            seen["stages"].append("cases")
            return {"ok": True, "output": json.dumps([
                {"title": "answer.txt 内容正确", "steps": ["cat answer.txt"], "expect": "输出 42"},
                {"title": "文件能读", "steps": ["test -r answer.txt"], "expect": "退出码 0"},
            ], ensure_ascii=False)}
        if "_testexec_" in job_id:
            seen["stages"].append("testexec")
            return {"ok": True, "output": json.dumps([
                {"id": "C1", "status": "pass", "note": "cat 得到 42"},
                {"id": "C2", "status": "pass", "note": "退出码 0"},
            ], ensure_ascii=False)}
        if "_analysis_" in job_id or "_design_" in job_id:
            seen["stages"].append(job_id.split("_")[2])
            return {"ok": True, "output": DOC}
        if "_docs_" in job_id:
            # 文档保鲜段：这一轮不改文件，走「没有文档需要更新」那条通过路径
            seen["stages"].append("docs")
            return {"ok": True, "output": "## 改了哪些文档\n无\n## 每条改动的依据\n本轮只产出 answer.txt，没有文档描述它。\n"
                                      "## 顺手改的注释\n无\n## 判断为不需要改的地方及理由\n仓库里只有 README。\n## 遗留问题\n无"}
        seen["stages"].append("dev")
        value = queue.pop(0) if queue else "42"
        Path(cwd, "answer.txt").write_text(value + "\n", encoding="utf-8")
        return {"ok": True, "output": f"写了 answer.txt={value}", "session": "s1"}
    return run


RUNNING = {"implementing", "ci_running", "reviewing", "queued"}


def _wait(svc: FactoryService, pid: str, tid: str, timeout: float = 90.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        ticket = svc.get_ticket(pid, tid)["ticket"]
        if ticket["status"] not in RUNNING:
            return ticket
        time.sleep(0.2)
    raise AssertionError("工单在超时时间内没有结束")


def _advance(svc: FactoryService, pid: str, tid: str, rounds: int = 10) -> dict:
    """把工单往下推：闸门自动放行，直到它停在需要人看的地方。"""
    ticket = svc.get_ticket(pid, tid)["ticket"]
    if ticket["status"] in RUNNING:
        ticket = _wait(svc, pid, tid)
    if ticket["status"] in {"queued", "changes_requested"}:
        svc.start_attempt(pid, tid)
        ticket = _wait(svc, pid, tid)
    for _ in range(rounds):
        if ticket["status"] == "queued":
            # 一段通过后会自动接下一段（比如测试过了接着做文档保鲜）
            svc.start_attempt(pid, tid)
            ticket = _wait(svc, pid, tid)
        elif ticket["status"] == "awaiting_gate":
            svc.stage_gate(pid, tid, "approve", note="测试放行")
            ticket = _wait(svc, pid, tid)
        else:
            return ticket
    return ticket


def _drive(svc: FactoryService, pid: str, tid: str) -> dict:
    """从建单一路推到 ready_to_merge（两个闸门都放行）。"""
    svc.start_attempt(pid, tid)
    ticket = _wait(svc, pid, tid)
    return _advance(svc, pid, tid)


def test_ticket_runs_through_five_stages_and_merges(tmp_path: Path, repo: Path):
    seen: dict = {}
    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable,
                         agent_runner=_runner(seen))
    svc.create_project({"id": "p1", "name": "demo", "repo": str(repo), "checks": [CHECK],
                        "budget": 10, "workCopy": False})
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt",
                             "brief": "写一个内容为 42 的文件", "acceptance": ["answer.txt 内容为 42"]})

    svc.start_attempt("p1", "t1")
    first = _wait(svc, "p1", "t1")
    assert first["status"] == "awaiting_gate"
    assert first["stage"] == "analysis"
    assert first["gate"]["stage"] == "analysis"

    ticket = _advance(svc, "p1", "t1")
    assert ticket["status"] == "ready_to_merge"
    assert ticket["stage"] == "merge"
    # 七段：分析、设计两份文档 + 开发一次提交 + 测试先出用例 + 按清单执行 + 文档保鲜
    assert seen["stages"] == ["analysis", "design", "dev", "cases", "testexec", "docs"]
    attempts = svc.get_ticket("p1", "t1")["attempts"]
    assert [a["stage"] for a in attempts] == ["analysis", "design", "dev",
                                              "test", "test", "docs"]
    dev = attempts[2]
    assert dev["changes"] == ["answer.txt"]
    assert dev["review"]["verdict"] == "approve"
    # 第 4 轮只出用例清单，不碰仓库；第 5 轮才按清单执行
    assert attempts[3]["cases"] and attempts[3]["commit"] == ""
    assert attempts[4]["ci"]["status"] == "pass"
    assert attempts[4]["tested_from"] == 3
    assert [c["status"] for c in ticket["testCases"]["lastResults"]] == ["pass", "pass"]
    # 文档保鲜段接在测试之后；测试轮沿用开发轮的提交，所以记的是第 5 轮
    assert attempts[5]["docs_from"] == 5
    assert attempts[5]["commit"] == attempts[4]["commit"]
    assert ticket["pr"]["branch"] == "factory/t1-3"
    # 分支真的在 git 里，且基线还没被改
    assert _git(repo, "branch", "--list", "factory/t1-3")
    assert not (repo / "answer.txt").exists()
    stages = {s["stage"]: s["state"] for s in ticket["stages"]}
    assert stages == {"analysis": "approved", "design": "approved",
                      "dev": "passed", "test": "passed", "docs": "passed"}

    merged = svc.merge("p1", "t1")
    assert merged["ticket"]["status"] == "merged"
    assert (repo / "answer.txt").read_text(encoding="utf-8").strip() == "42"
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"


def test_test_cases_can_be_edited_and_rejected_before_running(tmp_path: Path, repo: Path):
    """测试段先出用例清单：人改了用例、退回重出，都按人这一版走。"""
    seen: dict = {}
    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable,
                         agent_runner=_runner(seen))
    svc.create_project({"id": "p1", "repo": str(repo), "checks": [CHECK], "budget": 10,
                        "requireReview": False})
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt",
                             "brief": "写一个内容为 42 的文件"})
    svc.start_attempt("p1", "t1")
    wait = lambda: _wait(svc, "p1", "t1", timeout=300)
    ticket = wait()
    # 分析、设计两个闸门放行，停在开发上
    for _ in range(2):
        svc.stage_gate("p1", "t1", "approve", note="ok")
        ticket = wait()
    assert ticket["stage"] == "test"
    # 开发跑完后停在用例复核，而不是直接进测试执行
    assert ticket["status"] == "awaiting_gate"
    assert ticket["gate"]["stage"] == "test_cases"
    cases = ticket["testCases"]["cases"]
    assert [c["title"] for c in cases] == ["answer.txt 内容正确", "文件能读"]
    assert "testexec" not in seen["stages"]

    # 人改用例：删掉一条、改标题、加一条
    edited = svc.save_test_cases("p1", "t1", {"cases": [
        {"title": "内容只有 42", "steps": "cat answer.txt", "expect": "42"},
        {"title": "行尾只有一个换行", "steps": ["wc -l"], "expect": "1"},
    ]})
    assert [c["id"] for c in edited["ticket"]["testCases"]["cases"]] == ["C1", "C2"]
    assert edited["ticket"]["testCases"]["cases"][0]["steps"] == ["cat answer.txt"]

    # 退回：理由要带进下一版用例的提示词里，人改的内容保留到重出之前
    svc.stage_gate("p1", "t1", "reject", note="补一条异常输入")
    ticket = wait()
    assert ticket["status"] == "awaiting_gate"
    assert ticket["gate"]["stage"] == "test_cases"
    assert "补一条异常输入" in seen["prompts"][-1]
    assert ticket["testCases"]["status"] == "pending"

    # 复核通过后才真跑，且跑的就是这一版清单
    svc.stage_gate("p1", "t1", "approve", note="可以")
    ticket = wait()
    assert "testexec" in seen["stages"]
    assert ticket["testCases"]["status"] == "approved"
    assert len(ticket["testCases"]["lastResults"]) == 2


def test_gate_reject_reruns_same_stage_with_the_reason(tmp_path: Path, repo: Path):
    seen: dict = {}
    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable,
                         agent_runner=_runner(seen))
    svc.create_project({"id": "p1", "repo": str(repo), "checks": [CHECK], "budget": 10})
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt"})
    svc.start_attempt("p1", "t1")
    ticket = _wait(svc, "p1", "t1")
    assert ticket["stage"] == "analysis"

    # 退回：不用人再点一次，工厂自动按理由重做这一段
    svc.stage_gate("p1", "t1", "reject", note="验收条件要写清只允许 42")
    ticket = _wait(svc, "p1", "t1")
    assert ticket["status"] == "awaiting_gate"
    assert ticket["stage"] == "analysis"
    attempts = svc.get_ticket("p1", "t1")["attempts"]
    assert [a["stage"] for a in attempts] == ["analysis", "analysis"]
    assert (attempts[1]["artifact"] or "").strip()
    assert "验收条件要写清只允许 42" in seen["prompts"][-1]

    ticket = _advance(svc, "p1", "t1")
    assert ticket["status"] == "ready_to_merge"


def test_test_failure_goes_back_to_dev_then_passes(tmp_path: Path, repo: Path):
    seen: dict = {}
    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable,
                         agent_runner=_runner(seen, values=["41", "42"]))
    svc.create_project({"id": "p1", "repo": str(repo), "checks": [CHECK], "budget": 10,
                        "requireReview": False})
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt"})
    ticket = _drive(svc, "p1", "t1")
    assert ticket["status"] == "changes_requested"
    assert ticket["stage"] == "dev"  # 测试戳穿实现，回开发段

    ticket = _advance(svc, "p1", "t1")
    assert ticket["status"] == "ready_to_merge"
    attempts = svc.get_ticket("p1", "t1")["attempts"]
    assert [a["stage"] for a in attempts] == ["analysis", "design", "dev", "test", "test",
                                              "dev", "test", "test", "docs"]
    # 第二轮开发从上一轮的提交接上，不是从基线重开
    assert attempts[5]["continued_from"] == attempts[2]["commit"]


def test_hold_stops_after_dev_and_resume_finishes(tmp_path: Path, repo: Path):
    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable,
                         agent_runner=_runner())
    svc.create_project({"id": "p1", "repo": str(repo), "checks": [CHECK], "budget": 10})
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt"})
    # 设计段复核通过、进开发之前按暂停
    svc.start_attempt("p1", "t1")
    _wait(svc, "p1", "t1")
    svc.stage_gate("p1", "t1", "approve", note="设计可以")
    ticket = _wait(svc, "p1", "t1")
    assert ticket["status"] == "awaiting_gate" and ticket["stage"] == "design"
    svc.set_hold("p1", "t1", True)
    svc.stage_gate("p1", "t1", "approve", note="设计可以")
    ticket = _wait(svc, "p1", "t1")
    assert ticket["status"] == "held"
    assert ticket["stage"] == "test"
    assert ticket["hold"] is True
    attempts = svc.get_ticket("p1", "t1")["attempts"]
    assert [a["stage"] for a in attempts] == ["analysis", "design", "dev"]
    assert attempts[-1]["status"] == "passed"

    # 点「继续」：清掉暂停，从开发那一轮的结果直接进测试，测试过了再自动做文档保鲜
    svc.start_attempt("p1", "t1", {"resume": True})
    ticket = _advance(svc, "p1", "t1")
    assert ticket["hold"] is False
    assert ticket["status"] == "ready_to_merge"
    last = svc.get_ticket("p1", "t1")["attempts"]
    assert last[-1]["stage"] == "docs"
    assert last[-2]["tested_from"] == 3


def test_rewind_from_dev_back_to_design_rebuilds_from_base(tmp_path: Path, repo: Path):
    seen: dict = {}
    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable,
                         agent_runner=_runner(seen))
    svc.create_project({"id": "p1", "repo": str(repo), "checks": [CHECK], "budget": 10})
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt"})
    svc.set_hold("p1", "t1", True)
    ticket = _drive(svc, "p1", "t1")
    assert ticket["status"] == "held" and ticket["stage"] == "test"
    dev_commit = svc.get_ticket("p1", "t1")["attempts"][2]["commit"]
    assert dev_commit

    with pytest.raises(ValueError):
        svc.rewind("p1", "t1", "design", note="")   # 理由必填
    with pytest.raises(ValueError):
        svc.rewind("p1", "t1", "dev", note="想回开发段")  # 只能打回分析/设计

    ticket = svc.rewind("p1", "t1", "design", note="验收标准要改成允许 42.0")
    assert ticket["ticket"]["stage"] == "design"
    assert ticket["ticket"]["rewind"]["to"] == "design"
    # 暂停是黏性的：打回重做期间仍然停着，开发再次通过后照样等人点「继续」
    assert ticket["ticket"]["hold"] is True
    # 阶段记录被裁到打回目标：分析和设计重来，开发/测试的旧结论作废
    stages = {s["stage"]: s["state"] for s in ticket["ticket"]["stages"]}
    assert stages["analysis"] == "approved"
    assert stages["design"] == "rewound"
    assert "dev" not in stages and "test" not in stages

    ticket = _wait(svc, "p1", "t1")
    assert ticket["status"] == "awaiting_gate" and ticket["stage"] == "design"
    assert "验收标准要改成允许 42.0" in seen["prompts"][-1]

    svc.stage_gate("p1", "t1", "approve", note="按新版设计做")
    ticket = _wait(svc, "p1", "t1")
    attempts = svc.get_ticket("p1", "t1")["attempts"]
    new_dev = [a for a in attempts if a["stage"] == "dev"][-1]
    # 打回之后开发从基线重做，不再接旧提交
    assert new_dev["continued_from"] == ""
    assert new_dev["commit"] and new_dev["commit"] != dev_commit
    ticket = _advance(svc, "p1", "t1")
    assert ticket["status"] == "held"
    svc.start_attempt("p1", "t1", {"resume": True})
    # 恢复后按新版重新出用例清单，还要人复核一次
    ticket = _advance(svc, "p1", "t1")
    assert ticket["status"] == "ready_to_merge"


def test_review_reject_blocks_without_marking_ready(tmp_path: Path, repo: Path):
    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable,
                         agent_runner=_runner(review="garbage"))
    svc.create_project({"id": "p1", "repo": str(repo), "checks": [CHECK], "budget": 4})
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt"})
    ticket = _drive(svc, "p1", "t1")
    assert ticket["status"] == "changes_requested"
    dev = [a for a in svc.get_ticket("p1", "t1")["attempts"] if a["stage"] == "dev"][0]
    assert dev["review"]["verdict"] == "request_changes"
    with pytest.raises(ValueError):
        svc.merge("p1", "t1")


def test_no_budget_limit_any_more(tmp_path: Path, repo: Path):
    """预算已经取消：项目里就算还写着旧的 budget=1，也不会再把工单拦下来。"""
    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable,
                         agent_runner=_runner())
    svc.create_project({"id": "p1", "repo": str(repo), "checks": [CHECK], "budget": 1})
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt"})
    svc.start_attempt("p1", "t1")
    _wait(svc, "p1", "t1")
    svc.stage_gate("p1", "t1", "approve", note="分析可以")
    _wait(svc, "p1", "t1")   # 第 2 轮照样能跑，不再看 budget
    assert svc.get_ticket("p1", "t1")["attempts"] != []


def test_dirty_worktree_is_refused_instead_of_overwritten(tmp_path: Path, repo: Path):
    # 关掉工作副本（原地在用户仓库里干活）时，脏工作区必须拒绝而不是覆盖
    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable,
                         agent_runner=_runner())
    svc.create_project({"id": "p1", "repo": str(repo), "checks": [CHECK], "budget": 5,
                        "workCopy": False})
    svc.create_ticket("p1", {"id": "t1", "title": "产出 answer.txt"})
    # 直接把工单放到开发段，模拟「到开发时仓库是脏的」
    ticket = svc.store.load_ticket("p1", "t1")
    ticket["stage"] = "dev"
    svc.store.save_ticket(ticket)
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
