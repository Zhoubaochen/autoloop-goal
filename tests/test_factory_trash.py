"""回收站与排队预估：删了能撤销、不覆盖、token 不让穿越，排队给得出量级。"""
import subprocess

import pytest

from autoloop.factory.service import FactoryService


def _git_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    run = lambda *a: subprocess.run(["git", *a], cwd=path, check=True,
                                    capture_output=True, text=True)
    run("init", "-q")
    run("config", "user.email", "t@example.com")
    run("config", "user.name", "t")
    (path / "README.md").write_text("demo\n", encoding="utf-8")
    run("add", "-A")
    run("commit", "-qm", "init")
    return str(path)


@pytest.fixture()
def svc(tmp_path):
    root = tmp_path / "factory"
    root.mkdir()
    return FactoryService(root)


@pytest.fixture()
def repo(tmp_path):
    return _git_repo(tmp_path / "repo")


def _mk(svc, repo):
    p = svc.create_project({"id": "p_trash", "name": "回收站项目", "repo": repo})
    t = svc.create_ticket(p["id"], {"title": "被删的工单", "brief": "随便写点",
                                    "acceptance": ["能跑"]})
    return p["id"], t["id"]


def test_delete_ticket_then_restore(svc, repo):
    pid, tid = _mk(svc, repo)
    out = svc.delete_ticket(pid, tid)
    assert out["trash"], "删除应返回回收站 token"
    assert [t["id"] for t in svc.store.list_tickets(pid)] == []

    svc.restore_trash(out["trash"])
    assert tid in [t["id"] for t in svc.store.list_tickets(pid)]

    with pytest.raises(Exception) as ei:
        svc.restore_trash(out["trash"])
    assert getattr(ei.value, "code", "") in {"trash_missing", "trash_conflict"}


def test_delete_project_then_restore(svc, repo):
    pid, _ = _mk(svc, repo)
    out = svc.delete_project(pid)
    assert out["trash"]
    assert svc.store.load_project(pid) is None
    svc.restore_trash(out["trash"])
    assert svc.store.load_project(pid) is not None


def test_restore_does_not_overwrite_existing(svc, repo):
    pid, tid = _mk(svc, repo)
    out = svc.delete_ticket(pid, tid)
    svc.store.save_ticket({"id": tid, "project": pid, "title": "新同名工单", "status": "ready",
                           "author": "local", "created_at": "2026-01-01T00:00:00+08:00"})
    with pytest.raises(Exception) as ei:
        svc.restore_trash(out["trash"])
    assert getattr(ei.value, "code", "") == "trash_conflict"
    assert svc.store.load_ticket(pid, tid)["title"] == "新同名工单"


@pytest.mark.parametrize("bad", ["../etc", "..", "a/b", "", "...", "x" * 200])
def test_trash_token_traversal_rejected(svc, bad):
    with pytest.raises(Exception) as ei:
        svc.restore_trash(bad)
    assert getattr(ei.value, "code", "") in {"trash_missing", "trash_conflict", "bad_token"}


def test_queue_eta_present_for_waiting(svc, repo):
    pid, tid = _mk(svc, repo)
    t = svc.store.load_ticket(pid, tid)
    t["status"] = "waiting"
    t["waiting"] = {"kind": "cap"}
    svc.store.save_ticket(t)
    for i, sec in enumerate([300, 420]):
        svc.store.save_attempt(pid, tid, i + 1,
                               {"n": i + 1, "status": "ok", "duration_sec": sec,
                                "started_at": "2026-01-01T00:00:00+08:00"})
    row = [x for x in svc.get_project(pid)["tickets"] if x["id"] == tid][0]
    assert "queue_pos" in row
    if row.get("queue_pos"):
        assert row.get("queue_eta_sec", 0) > 0
