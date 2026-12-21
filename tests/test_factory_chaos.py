"""软件工厂混沌测试：脏数据、并发、Agent 抽风、git 异常、重启、怪输入。

目的不是验证正常路径（那是 test_factory_flow 的活），而是验证这些情况下
**不崩、状态不烂、还能接着用**。
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from autoloop.factory.assistant import handle
from autoloop.factory.service import FactoryError, FactoryService

RUNNING = {"implementing", "ci_running", "reviewing", "queued"}


# ---------------- 脚手架 ----------------------------

def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t.t", *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr or proc.stdout)
    return proc.stdout.strip()


def _mk_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    (path / "README.md").write_text("demo\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "init")
    return path


def _doc_runner(prompt, cwd, job_id, cancel=None):
    if job_id.startswith("factory_review_"):
        return {"ok": True, "output": json.dumps({"verdict": "approve", "comments": []})}
    if "_analysis_" in job_id or "_design_" in job_id:
        return {"ok": True, "output": "- 需求：产出 answer.txt=42\n"}
    Path(cwd, "answer.txt").write_text("42\n", encoding="utf-8")
    return {"ok": True, "output": "写了 answer.txt=42"}


def _setup(tmp_path: Path, runner=None, checks=None):
    """一个干净项目 p1（真 git 仓库），返回 (service, repo)。"""
    repo = _mk_repo(tmp_path / "repo")
    svc = FactoryService(tmp_path / "f", python_venv=sys.executable,
                         agent_runner=runner or _doc_runner)
    body = {"id": "p1", "name": "p", "repo": str(repo), "baseBranch": "main"}
    if checks:
        body["checks"] = checks
    svc.create_project(body)
    return svc, repo


def _wait(svc: FactoryService, pid: str, tid: str, timeout: float = 60.0) -> dict:
    # 60 秒而不是 30：默认开了工作副本，第一次用到仓库时要 clone 一份（Windows 上
    # 几秒），再加上 dev/test 两段真跑，30 秒会误报超时。
    deadline = time.time() + timeout
    while time.time() < deadline:
        t = svc.get_ticket(pid, tid)["ticket"]
        if t["status"] not in RUNNING:
            return t
        time.sleep(0.2)
    raise AssertionError("工单在超时时间内没有结束")


def _ticket(svc: FactoryService, pid: str, tid: str = "", **kw) -> dict:
    body = {"title": "混沌单", "brief": "b", "acceptance": ["a"]}
    if tid:
        body["id"] = tid
    body.update(kw)
    return svc.create_ticket(pid, body)


# ---------------- 1. 脏数据 ----------------------------

def test_duck_typed_ticket_json_does_not_break_lists(tmp_path):
    """工单 json 少字段（老版本/手改/半截写入）不能让列表和详情整页 500。"""
    svc, _ = _setup(tmp_path)
    _ticket(svc, "p1", "t_ok")
    bad = svc.store.ticket_path("p1", "t_min")
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text(json.dumps({"id": "t_min"}, ensure_ascii=False), encoding="utf-8")

    projects = svc.list_projects()
    assert projects, "项目列表不能整个失败"
    detail = svc.get_project("p1")
    ids = [t["id"] for t in detail["tickets"]]
    assert "t_min" in ids
    assert all(t.get("status") for t in detail["tickets"]), "缺状态得给个默认值"
    svc.metrics("p1")  # 不能抛
    svc.get_ticket("p1", "t_min")


def test_corrupt_attempt_json_does_not_break_detail(tmp_path):
    svc, _ = _setup(tmp_path)
    _ticket(svc, "p1", "t1")
    folder = svc.store.attempt_dir("p1", "t1", 1)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "attempt.json").write_text("{坏了", encoding="utf-8")
    payload = svc.get_ticket("p1", "t1")
    assert payload["ticket"]["id"] == "t1"
    assert isinstance(payload.get("attempts") or [], list)


def test_invalid_ticket_id_is_rejected_not_crash(tmp_path):
    """路径穿越 id 必须被拒，不能真的去读上面的目录。"""
    svc, _ = _setup(tmp_path)
    with pytest.raises((FactoryError, ValueError)):
        svc.get_ticket("p1", "../../../etc/passwd")
    with pytest.raises((FactoryError, ValueError)):
        svc.delete_ticket("p1", "../p1")


def test_null_bytes_and_huge_title_survive(tmp_path):
    svc, _ = _setup(tmp_path)
    big = "标题" * 20000
    t = _ticket(svc, "p1", "t_big", title=big, brief="有\x00空字符", acceptance=["a\x00b"])
    got = svc.store.load_ticket("p1", t["id"])
    assert got and got["id"] == t["id"], "怪字符不能让工单读不回来"
    svc.list_projects()


# ---------------- 2. 并发 ----------------------------

def test_concurrent_start_only_one_wins(tmp_path):
    """八个请求同时点「跑一轮」：只能起一轮，不能出现两个同号 attempt。"""
    gate = threading.Event()

    def slow(prompt, cwd, job_id, cancel=None):
        gate.wait(2.0)
        return {"ok": True, "output": "- 需求\n"}

    svc, _ = _setup(tmp_path, slow)
    _ticket(svc, "p1", "t1")

    errors: list[Exception] = []
    ok: list[int] = []

    def fire():
        try:
            res = svc.start_attempt("p1", "t1")
            ok.append(res["attempt"]["attempt"])
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    ts = [threading.Thread(target=fire) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    gate.set()
    _wait(svc, "p1", "t1")
    assert len(ok) == 1, f"应当只有一次成功，实际 {len(ok)}：{ok}"
    assert all(isinstance(e, FactoryError) for e in errors)
    nums = [a["attempt"] for a in svc.store.list_attempts("p1", "t1")]
    assert len(nums) == len(set(nums)) == 1, f"attempt 编号重复了：{nums}"


def test_delete_while_attempt_thread_finishing_leaves_no_orphan(tmp_path):
    """跑动的线程收尾时工单已被删：不能留下没有 json 的孤儿 attempt 目录。"""
    started = threading.Event()

    def slow(prompt, cwd, job_id, cancel=None):
        started.set()
        time.sleep(1.2)
        return {"ok": True, "output": "- 需求\n"}

    svc, _ = _setup(tmp_path, slow)
    _ticket(svc, "p1", "t1")
    svc.start_attempt("p1", "t1")
    assert started.wait(5), "Agent 没起来"
    svc.cancel_attempt("p1", "t1")
    time.sleep(0.5)
    svc.delete_ticket("p1", "t1")
    time.sleep(3.0)
    folder = svc.store.project_dir("p1") / "tickets" / "t1"
    assert not folder.exists(), f"删完又冒出来孤儿目录：{folder}"
    svc.list_projects()


# ---------------- 3. Agent 抽风 ----------------------------

def test_agent_exploding_blocks_then_retry_works(tmp_path):
    calls = {"n": 0}

    def boom(prompt, cwd, job_id, cancel=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("Agent 进程崩了")
        return _doc_runner(prompt, cwd, job_id)

    svc, _ = _setup(tmp_path, boom)
    _ticket(svc, "p1", "t1")
    svc.start_attempt("p1", "t1")
    t = _wait(svc, "p1", "t1")
    assert t["status"] == "blocked"
    assert "RuntimeError" in (t.get("blocked") or ""), t.get("blocked")
    svc.start_attempt("p1", "t1")  # 不能因为一次崩就再也启动不了
    _wait(svc, "p1", "t1")


@pytest.mark.parametrize("output,code", [
    ("", "artifact_empty"),
    ("   \n\t  ", "artifact_empty"),
])
def test_empty_agent_output_is_explained(tmp_path, output, code):
    def empty(prompt, cwd, job_id, cancel=None):
        return {"ok": True, "output": output}

    svc, _ = _setup(tmp_path, empty)
    _ticket(svc, "p1", "t1")
    svc.start_attempt("p1", "t1")
    t = _wait(svc, "p1", "t1")
    assert t["status"] == "blocked"
    att = svc.store.list_attempts("p1", "t1")[-1]
    assert att.get("error_code") == code


def test_huge_agent_output_is_truncated(tmp_path):
    def huge(prompt, cwd, job_id, cancel=None):
        return {"ok": True, "output": "A" * (2 * 1024 * 1024)}

    svc, _ = _setup(tmp_path, huge)
    _ticket(svc, "p1", "t1")
    svc.start_attempt("p1", "t1")
    _wait(svc, "p1", "t1")
    att = svc.store.list_attempts("p1", "t1")[-1]
    assert len(str(att.get("artifact") or "")) <= 20000
    assert len(str(att.get("agent_output") or "")) <= 2000


# ---------------- 4. git / 环境异常 ----------------------------

def test_non_git_repo_blocks_with_hint(tmp_path):
    svc, repo = _setup(tmp_path)
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(FactoryError) as e1:
        svc.update_project("p1", {"repo": str(plain)})  # 换仓库这一步就会被拒
    assert e1.value.code == "repo_invalid"
    assert svc.get_project("p1")["repo"] == str(repo), "拒绝之后不能把项目改坏"

    svc2 = FactoryService(tmp_path / "f2", python_venv=sys.executable,
                          agent_runner=_doc_runner)
    with pytest.raises(FactoryError) as e:
        svc2.create_project({"id": "p2", "name": "p", "repo": str(plain), "baseBranch": "main"})
    assert e.value.code == "repo_invalid"


def test_repo_path_vanishes_before_run_blocks(tmp_path):
    """登记时仓库可用，开工前目录被删了：要 block 并写清原因，不是抛上层崩掉。"""
    svc, repo = _setup(tmp_path)
    _ticket(svc, "p1", "t1")
    subprocess.run(["cmd", "/c", "rmdir", "/s", "/q", str(repo)], capture_output=True)
    svc.start_attempt("p1", "t1")
    t = _wait(svc, "p1", "t1")
    assert t["status"] == "blocked"
    att = svc.store.list_attempts("p1", "t1")[-1]
    assert att.get("error"), "必须把原因写进轮次，别让人猜"
    assert svc.get_ticket("p1", "t1")["ticket"]["id"] == "t1"


def test_merge_when_base_branch_disappeared_is_an_error_not_a_crash(tmp_path):
    svc, _ = _setup(tmp_path)
    _ticket(svc, "p1", "t1")
    ticket = svc.store.load_ticket("p1", "t1")
    ticket["status"] = "ready_to_merge"
    ticket["stage"] = "merge"
    ticket["pr"] = {"base": "gone-branch", "branch": "factory/t1-1", "head_sha": "deadbeef"}
    svc.store.save_ticket(ticket)
    with pytest.raises(Exception):
        svc.merge("p1", "t1")
    assert svc.get_ticket("p1", "t1")["ticket"]["status"] == "ready_to_merge"


# ---------------- 5. 重启 ----------------------------

def test_restart_recovers_half_run_ticket(tmp_path):
    """模拟上一个进程跑到一半就死了：新进程起来要把这单降级，而不是永远卡住。"""
    svc, _ = _setup(tmp_path)
    _ticket(svc, "p1", "t1")
    ticket = svc.store.load_ticket("p1", "t1")
    ticket.update({"status": "implementing", "stage": "dev", "attempts": [1], "attempt": 1})
    svc.store.save_ticket(ticket)
    svc.store.save_attempt("p1", "t1", 1, {"attempt": 1, "status": "running",
                                           "started_at": "2026-12-16T23:00:00+08:00"})

    fresh = FactoryService(tmp_path / "f", python_venv=sys.executable,
                           agent_runner=_doc_runner)  # 新进程：启动时自己就会巡检一遍
    t = fresh.get_ticket("p1", "t1")["ticket"]
    assert t["status"] == "blocked"
    assert "服务重启" in (t.get("blocked") or "")
    att = fresh.store.list_attempts("p1", "t1")[-1]
    assert att["status"] == "failed" and att["error_code"] == "service_restart"
    assert fresh.recover_interrupted() == [], "已经收拾过的不能反复收拾"
    fresh.start_attempt("p1", "t1")
    _wait(fresh, "p1", "t1")


def test_orphan_attempt_dir_without_ticket_is_harmless(tmp_path):
    """有人删了工单 json，attempt 目录还在：列表/指标不能因此报错。"""
    svc, _ = _setup(tmp_path)
    _ticket(svc, "p1", "t1")
    folder = svc.store.attempt_dir("p1", "t1", 1)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "attempt.json").write_text('{"attempt":1,"status":"running"}', encoding="utf-8")
    svc.store.ticket_path("p1", "t1").unlink()
    assert folder.exists()
    assert [t["id"] for t in svc.store.list_tickets("p1")] == []
    svc.metrics("p1")
    svc.list_projects()


# ---------------- 6. 对话层怪输入 ----------------------------

def test_chat_with_huge_text_and_bad_agent_still_answers(tmp_path):
    """一句话几千字、Agent 又吐不出 JSON：要么给兜底结果，要么给能看懂的报错，不能 TypeError。"""
    def bad(prompt, cwd, job_id, cancel=None):
        return {"ok": True, "output": "不知道"}

    svc, _ = _setup(tmp_path, bad)
    res = handle(svc, "现在什么状态，" + "随便聊聊" * 2000, "p1", use_agent=True)
    assert res["reply"], "兜底也要有话说"

    with pytest.raises(FactoryError) as e:
        handle(svc, "随便聊聊" * 2000, "p1", use_agent=True)
    assert e.value.code == "not_understood"
    # Agent 有回复但没给出 JSON 计划：要说是「Agent 没接上」并给下一步，
    # 不能笼统说「我没认出你要做什么」——那样人不知道该换 Agent 还是换说法。
    assert "换个 Agent" in e.value.hint


def test_chat_on_empty_factory_explains_instead_of_exploding(tmp_path):
    svc = FactoryService(tmp_path / "f", python_venv=sys.executable,
                         agent_runner=_doc_runner)
    res = handle(svc, "现在什么状态")
    assert "一个项目都没有" in res["reply"], "空工厂问状态要直接说清楚，不能抛异常"
