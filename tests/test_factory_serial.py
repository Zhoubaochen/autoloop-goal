"""本轮四条硬化：项目级串行、心跳与跨进程取消、复核独立 Agent、工作副本默认开。

这些是「多 worker / 多单同时点开工 / 重启」这类现场才会踩的坑，每条都钉一个。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from autoloop.factory.service import HEARTBEAT_FRESH_SEC, FactoryService


class Rig:
    """可控假 Agent：每被调一次就挂住，等测试放行。"""

    def __init__(self, output: str = "# 需求分析\n范围：导出记录筛选\n"):
        self.lock = threading.Lock()
        self.events: list[threading.Event] = []
        self.calls = 0
        self.output = output

    def runner(self, prompt, cwd, job, cancel=None):
        ev = threading.Event()
        with self.lock:
            self.events.append(ev)
            self.calls += 1
        while not ev.wait(0.05):
            if cancel is not None and cancel.is_set():
                return {"ok": False, "error": "cancelled"}
        return {"ok": True, "output": self.output}

    def release(self, i=0):
        with self.lock:
            ev = self.events[i]
        ev.set()

    def release_all(self):
        with self.lock:
            events = list(self.events)
        for ev in events:
            ev.set()


def _svc(tmp_path, rig=None, max_runs=5):
    return FactoryService(tmp_path / "f", agent_runner=(rig or Rig()).runner,
                          max_runs=max_runs)


def _project(svc, pid="p1", **kw):
    svc.store.save_project({"id": pid, "name": pid, "repo": "",
                            "baseBranch": "main", **kw})


def _ticket(svc, tid, pid="p1", status="queued", **kw):
    svc.store.save_ticket({"id": tid, "project": pid, "title": kw.pop("title", f"工单 {tid}"),
                           "brief": "", "acceptance": [], "status": status,
                           "stage": "analysis", "attempts": [],
                           "created_at": "2026-12-17T09:00:00+08:00", **kw})


def _wait_until(fn, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.05)
    return False


# ---------------- 项目级串行 ----------------

def test_same_project_second_ticket_queues_even_with_free_slots(tmp_path):
    """槽位还有空，但同一个项目已经有一单在跑：第二单必须排队并说明为什么。"""
    rig = Rig()
    svc = _svc(tmp_path, rig, max_runs=5)
    _project(svc)
    _ticket(svc, "t_a")
    _ticket(svc, "t_b")

    first = svc.start_attempt("p1", "t_a", {}, actor="local")
    second = svc.start_attempt("p1", "t_b", {}, actor="local")

    assert first.get("attempt") and not first.get("queued")
    assert second.get("queued"), second
    assert second.get("reason") and "t_a" in second["reason"]
    by_id = {t["id"]: t for t in svc.get_project("p1")["tickets"]}
    assert by_id["t_b"]["status"] == "waiting"
    assert "t_a" in (by_id["t_b"].get("waiting") or {}).get("note", "")
    rig.release_all()


def test_different_projects_still_run_in_parallel(tmp_path):
    """串行只按项目算：两个项目各一单，应该都真跑起来。"""
    rig = Rig()
    svc = _svc(tmp_path, rig, max_runs=5)
    _project(svc, "p1")
    _project(svc, "p2")
    _ticket(svc, "t_1", pid="p1")
    _ticket(svc, "t_2", pid="p2")

    a = svc.start_attempt("p1", "t_1", {}, actor="local")
    b = svc.start_attempt("p2", "t_2", {}, actor="local")
    assert not a.get("queued") and not b.get("queued")
    rig.release_all()


def test_dead_ticket_does_not_block_project(tmp_path):
    """盘上写着 implementing、但心跳早断（上一进程的尸体）：不能一直占着项目。"""
    rig = Rig()
    svc = _svc(tmp_path, rig, max_runs=5)
    _project(svc)
    _ticket(svc, "t_dead", status="implementing", attempt=1)
    _ticket(svc, "t_new")

    started = svc.start_attempt("p1", "t_new", {}, actor="local")
    assert not started.get("queued"), started
    rig.release_all()


# ---------------- 心跳与跨进程取消 ----------------

def test_heartbeat_age_and_fresh_protection(tmp_path):
    """心跳新鲜 = 有别的进程在跑：巡检不许把它判死。"""
    svc = _svc(tmp_path)
    _project(svc)
    _ticket(svc, "t1", status="implementing", attempt=1)

    assert svc.heartbeat_age("p1", "t1", 1) == float("inf")
    svc._heartbeat("p1", "t1", 1, "dev")
    assert svc.heartbeat_age("p1", "t1", 1) < 5
    assert svc._alive("p1", "t1", 1)

    touched = svc.recover_interrupted()
    assert touched == [], touched
    assert svc.store.load_ticket("p1", "t1")["status"] == "implementing"


def test_stale_heartbeat_is_recovered(tmp_path):
    """心跳过期（进程被 kill -9 之类）：巡检照旧收掉它。"""
    svc = _svc(tmp_path)
    _project(svc)
    _ticket(svc, "t1", status="implementing", attempt=1)
    path = svc._hb_path("p1", "t1", 1)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"ts": time.time() - (HEARTBEAT_FRESH_SEC + 30)}),
                    encoding="utf-8")
    assert svc.recover_interrupted()
    assert svc.store.load_ticket("p1", "t1")["status"] != "implementing"


def test_cancel_from_other_process_writes_request(tmp_path):
    """别的进程在跑（本进程没有 cancel 事件，但心跳新鲜）：写取消请求，别报「没在跑」。"""
    svc = _svc(tmp_path)
    _project(svc)
    _ticket(svc, "t1", status="implementing", stage="dev", attempt=1)
    svc._heartbeat("p1", "t1", 1, "dev")

    res = svc.cancel_attempt("p1", "t1", actor="local")
    assert res.get("pending") is True and res.get("canceled") is False
    assert svc._cancel_requested("p1", "t1", 1)


def test_cancel_without_heartbeat_still_errors(tmp_path):
    """心跳也没有：这条确实没在跑，应该老实报错让人刷新。"""
    svc = _svc(tmp_path)
    _project(svc)
    _ticket(svc, "t1", status="implementing", stage="dev", attempt=1)
    with pytest.raises(Exception):
        svc.cancel_attempt("p1", "t1", actor="local")


# ---------------- 复核独立 Agent ----------------

def test_review_uses_project_review_agent(tmp_path):
    """配了 reviewAgent 就用它复核；没配就沿用实现 Agent。"""
    seen: list[str] = []

    def runner(prompt, cwd, job, cancel=None):
        seen.append(job)
        if job.startswith("factory_review_"):
            return {"ok": True, "output": json.dumps({"verdict": "approve", "comments": []})}
        return {"ok": True, "output": "# x\n"}

    svc = FactoryService(tmp_path / "f", agent_runner=runner, max_runs=2)
    agents = {"a_impl": {"type": "cli"}, "a_review": {"type": "cli"}}
    svc.agents = agents                      # 让校验认得这两个名字
    project = {"id": "p1", "name": "p1", "repo": "", "baseBranch": "main",
               "agent": "a_impl", "reviewAgent": "a_review"}
    got = svc._review(project, {"id": "t1", "project": "p1", "title": "x"}, "", str(tmp_path),
                      "p1", "t1", 1)
    assert got["verdict"] == "approve"
    assert seen and seen[-1].startswith("factory_review_")


def test_review_falls_back_to_impl_agent(tmp_path):
    """没有 reviewAgent 字段的老项目不能炸。"""
    svc = FactoryService(tmp_path / "f",
                         agent_runner=lambda p, c, j, cancel=None: {
                             "ok": True, "output": json.dumps({"verdict": "approve"})},
                         max_runs=2)
    project = {"id": "p1", "name": "p1", "repo": "", "baseBranch": "main", "agent": ""}
    got = svc._review(project, {"id": "t1", "project": "p1", "title": "x"}, "", str(tmp_path),
                      "p1", "t1", 1)
    assert got["verdict"] == "approve"


# ---------------- 工作副本默认开 ----------------

def test_workcopy_defaults_on_for_new_and_legacy_projects(tmp_path):
    svc = _svc(tmp_path)
    assert svc._workcopy({}) is True                       # 老项目没这个字段
    assert svc._workcopy({"workCopy": True}) is True
    assert svc._workcopy({"workCopy": False}) is False
    assert svc._workcopy({"workCopy": "false"}) is False   # 配置文件里写成字符串也认


def test_workcopy_end_to_end_branch_in_copy_and_merge_pushes_back(tmp_path):
    """默认工作副本：分支落在副本里，合并后再推回主仓库，用户仓库才真的落地。"""
    import subprocess

    def git(repo, *args):
        proc = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t",
                               "-c", "user.email=t@t", *args],
                              capture_output=True, text=True, encoding="utf-8")
        assert proc.returncode == 0, proc.stderr
        return proc.stdout.strip()

    main = tmp_path / "repo"
    main.mkdir()
    git(main, "init", "-b", "main")
    (main / "README.md").write_text("demo\n", encoding="utf-8")
    git(main, "add", "-A")
    git(main, "commit", "-m", "init")

    svc = _svc(tmp_path)
    svc.create_project({"id": "p1", "name": "demo", "repo": str(main), "baseBranch": "main"})
    project = svc.store.load_project("p1")
    assert svc._workcopy(project) is True

    work = svc._repo_for(project)
    assert work != str(main) and (Path(work) / ".git").exists()
    # 在副本里开分支、提交，主仓库不该看见
    git(work, "checkout", "-b", "factory/t1-1")
    (Path(work) / "answer.txt").write_text("42\n", encoding="utf-8")
    git(work, "add", "-A")
    git(work, "commit", "-m", "answer")
    assert git(main, "branch", "--list", "factory/t1-1") == ""

    _ticket(svc, "t1", status="ready_to_merge")
    ticket = svc.store.load_ticket("p1", "t1")
    ticket["pr"] = {"base": "main", "branch": "factory/t1-1", "files": 1,
                    "head_sha": git(work, "rev-parse", "HEAD")}
    svc.store.save_ticket(ticket)
    svc.prechecks = lambda *a, **k: []          # 预检另有测试，这里只验合并落点

    svc.merge("p1", "t1", actor="local")
    assert (main / "answer.txt").read_text(encoding="utf-8") == "42\n", \
        "合并发生在副本里，必须推回主仓库，否则用户仓库永远看不到结果"


def test_repo_for_respects_explicit_off(tmp_path):
    """显式关掉工作副本才原地在用户仓库干活；默认开时不会返回主仓库路径。"""
    svc = _svc(tmp_path)
    project = {"id": "p1", "repo": str(tmp_path / "repo"), "baseBranch": "main"}
    assert svc._repo_for({**project, "workCopy": False}) == project["repo"]

    # 默认开：走的是副本目录（这里仓库不存在，建副本会失败，正好证明它没直接返回主仓库）
    with pytest.raises(Exception):
        svc._repo_for(project)


# ---------------- 附件 .part 不漏 ----------------

def test_partial_files_are_not_listed(tmp_path):
    from autoloop import attachments as att
    folder = tmp_path / "att"
    folder.mkdir()
    (folder / "ok.txt").write_text("x", encoding="utf-8")
    (folder / "big.csv.part").write_bytes(b"half")
    names = [r["name"] for r in att.listing(folder)]
    assert names == ["ok.txt"]
    assert att.is_partial("big.csv.part") and not att.is_partial("big.csv")


def test_upload_failure_does_not_pollute_total(tmp_path):
    """超限文件失败后不能把字节数留在总量里，否则后一个正常文件会被误判超量。"""
    from autoloop.factory import attach

    class Store:
        root = tmp_path

        def attach_dir(self, pid, tid):
            p = tmp_path / pid / tid
            p.mkdir(parents=True, exist_ok=True)
            return p

    class FakeUpload:
        def __init__(self, name: str, size: int):
            import io
            self.filename = name
            self.stream = io.BytesIO(b"z" * size)

    # 用一个刚好超过单文件上限的，再跟上一个小文件：小文件必须能存下来
    big = attach.MAX_FILE_BYTES + 1024
    res = attach.save(Store(), "p", "t", [FakeUpload("big.bin", big),
                                         FakeUpload("small.txt", 10)])
    assert [f["name"] for f in res["failed"]] == ["big.bin"]
    assert res["saved"] == ["small.txt"]
