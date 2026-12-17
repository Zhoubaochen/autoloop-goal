"""一键同步基线：目录信息、落后计数、合进工单分支、冲突与脏工作区不硬来。"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from autoloop.factory.service import FactoryError, FactoryService


def _g(repo: Path, *args: str) -> str:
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
    _g(path, "init", "-q", "-b", "master")
    (path / "a.txt").write_text("one\n", encoding="utf-8")
    _g(path, "add", "-A")
    _g(path, "commit", "-qm", "init")
    return path


@pytest.fixture()
def svc(tmp_path: Path) -> FactoryService:
    (tmp_path / "factory").mkdir()
    return FactoryService(tmp_path / "factory")


@pytest.fixture()
def pid(svc, repo) -> str:
    svc.create_project({"id": "p1", "name": "p1", "repo": str(repo),
                        "baseBranch": "master", "workCopy": True})
    return "p1"


def _ticket(svc, own=True, tid="t_sync"):
    tk = {"id": tid, "project": "p1", "title": "t", "brief": "", "acceptance": ["x"],
          "ownWork": own, "status": "ready", "attempts": [], "attempt": 0,
          "human_review": {}, "merge": {}, "created_at": "2026-01-01T00:00:00",
          "updated_at": "2026-01-01T00:00:00", "author": "t"}
    svc.store.save_ticket(tk)
    return svc.store.load_ticket("p1", tid)


def _advance(repo: Path, name="b.txt", text="x"):
    (repo / name).write_text(text, encoding="utf-8")
    _g(repo, "add", "-A")
    _g(repo, "commit", "-qm", f"up {name}")


def _run_branch(work: Path, branch="factory/t_sync", name="w.txt", text="w"):
    """模拟工厂跑了一轮：切出工单分支并提交一次。"""
    _g(work, "config", "user.email", "t@t.t")
    _g(work, "config", "user.name", "t")
    _g(work, "checkout", "-q", "-B", branch, "master")
    (work / name).write_text(text, encoding="utf-8")
    _g(work, "add", "-A")
    _g(work, "commit", "-qm", "work")
    _g(work, "checkout", "-q", "master")


def test_work_info_before_and_after_copy(svc, pid, repo):
    tk = _ticket(svc)
    info = svc.get_ticket(pid, tk["id"])["ticket"]["work"]
    assert info["dir"].endswith("work-t_sync") and info["exists"] is False
    svc._repo_for(svc.store.load_project(pid), tk)
    info = svc.get_ticket(pid, tk["id"])["ticket"]["work"]
    assert info["exists"] is True and info["behind"] == 0 and info["own"] is True


def test_work_info_counts_behind_without_fetch(svc, pid, repo):
    tk = _ticket(svc)
    svc._repo_for(svc.store.load_project(pid), tk)
    _advance(repo)
    _advance(repo, "c.txt")
    assert svc.work_info(svc.store.load_project(pid), tk)["behind"] == 2


def test_sync_base_moves_ref(svc, pid, repo):
    tk = _ticket(svc)
    svc._repo_for(svc.store.load_project(pid), tk)
    _advance(repo)
    out = svc.sync_base(pid, tk["id"])
    assert out["behind"] == 1 and out["merged"] is False
    assert out["work"]["behind"] == 0


def test_sync_base_merges_into_ticket_branch(svc, pid, repo):
    tk = _ticket(svc)
    work = Path(svc._repo_for(svc.store.load_project(pid), tk))
    _run_branch(work)
    tk["pr"] = {"branch": "factory/t_sync", "base": "master"}
    svc.store.save_ticket(tk)
    _advance(repo, "b.txt")
    out = svc.sync_base(pid, tk["id"])
    assert out["merged"] is True and out["merged_into"] == "factory/t_sync"
    assert _g(work, "merge-base", "--is-ancestor", _g(repo, "rev-parse", "master"),
              "factory/t_sync") == ""
    # 干完活回到基线分支，别把下一条单留在工单分支上
    assert _g(work, "rev-parse", "--abbrev-ref", "HEAD") == "master"


def test_sync_base_conflict_leaves_everything_alone(svc, pid, repo):
    tk = _ticket(svc)
    work = Path(svc._repo_for(svc.store.load_project(pid), tk))
    _run_branch(work, name="a.txt", text="mine\n")
    tk["pr"] = {"branch": "factory/t_sync", "base": "master"}
    svc.store.save_ticket(tk)
    (repo / "a.txt").write_text("theirs\n", encoding="utf-8")
    _g(repo, "add", "-A")
    _g(repo, "commit", "-qm", "theirs")
    before = _g(work, "rev-parse", "factory/t_sync")
    with pytest.raises(FactoryError) as err:
        svc.sync_base(pid, tk["id"])
    assert err.value.code == "base_conflict"
    assert _g(work, "rev-parse", "factory/t_sync") == before, "冲突时不许改工单分支"
    assert _g(work, "status", "--porcelain") == "", "冲突必须 abort 干净"


def test_sync_base_refuses_dirty_worktree(svc, pid, repo):
    tk = _ticket(svc)
    work = Path(svc._repo_for(svc.store.load_project(pid), tk))
    (work / "dirty.txt").write_text("x", encoding="utf-8")
    _advance(repo)
    with pytest.raises(FactoryError) as err:
        svc.sync_base(pid, tk["id"])
    assert err.value.code == "work_dirty"
    assert (work / "dirty.txt").exists(), "不许覆盖没提交的改动"


def test_sync_base_refuses_when_running(svc, pid, repo):
    tk = _ticket(svc)
    svc._repo_for(svc.store.load_project(pid), tk)
    tk["status"] = "implementing"
    svc.store.save_ticket(tk)
    with pytest.raises(FactoryError) as err:
        svc.sync_base(pid, tk["id"])
    assert err.value.code == "ticket_running"


def test_sync_base_refuses_without_workcopy(svc, repo):
    svc.create_project({"id": "p2", "name": "p2", "repo": str(repo),
                        "baseBranch": "master", "workCopy": False})
    tk = {"id": "t2", "project": "p2", "title": "t", "brief": "", "acceptance": [],
          "ownWork": True, "status": "ready", "attempts": [], "attempt": 0,
          "human_review": {}, "merge": {},
          "created_at": "2026-01-01T00:00:00", "updated_at": "2026-01-01T00:00:00"}
    svc.store.save_ticket(tk)
    with pytest.raises(FactoryError) as err:
        svc.sync_base("p2", "t2")
    assert err.value.code == "no_workcopy"


def test_sync_base_builds_copy_when_missing(svc, pid, repo):
    tk = _ticket(svc)
    out = svc.sync_base(pid, tk["id"])
    assert out["created"] is True and out["work"]["exists"] is True


def test_sync_base_shared_project_uses_shared_dir(svc, repo):
    """没勾独立目录的单，同步的是项目共用目录。"""
    svc.create_project({"id": "p3", "name": "p3", "repo": str(repo),
                        "baseBranch": "master", "workCopy": True})
    tk = {"id": "t3", "project": "p3", "title": "t", "brief": "", "acceptance": [],
          "ownWork": False, "status": "ready", "attempts": [], "attempt": 0,
          "human_review": {}, "merge": {},
          "created_at": "2026-01-01T00:00:00", "updated_at": "2026-01-01T00:00:00"}
    svc.store.save_ticket(tk)
    out = svc.sync_base("p3", "t3")
    assert Path(out["work"]["dir"]).name == "work"
