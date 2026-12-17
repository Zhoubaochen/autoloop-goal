"""工单独立目录：勾了后这张单在自己的 work-<tid> 里干活，不再跟大家共用一份。"""
import subprocess
from pathlib import Path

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


def _proj(svc, repo):
    return svc.create_project({"id": "p_own", "name": "独立目录项目", "repo": repo,
                               "baseBranch": "master"})


def _ticket(svc, p, own, title="改点东西"):
    return svc.create_ticket(p["id"], {"title": title, "acceptance": ["能跑"],
                                      "ownWork": own})


def _mk(svc, repo, own, title="改点东西"):
    p = _proj(svc, repo)
    return p, _ticket(svc, p, own, title)


def test_flag_saved_and_exposed(svc, repo):
    p, t = _mk(svc, repo, own=True)
    assert t["ownWork"] is True
    assert svc.store.load_ticket(p["id"], t["id"])["ownWork"] is True
    row = [x for x in svc.get_project(p["id"])["tickets"] if x["id"] == t["id"]][0]
    assert row["ownWork"] is True, "列表摘要要带出去，前端才画得出标记"


def test_default_is_shared(svc, repo):
    p, t = _mk(svc, repo, own=False)
    assert t["ownWork"] is False
    assert svc._own_work(svc.store.load_project(p["id"]),
                         svc.store.load_ticket(p["id"], t["id"])) is False


def test_paths_are_per_ticket(svc, repo):
    p, t1 = _mk(svc, repo, own=True)
    t2 = _ticket(svc, p, True, "另一张单")
    proj = svc.store.load_project(p["id"])
    a = Path(svc._repo_for(proj, svc.store.load_ticket(p["id"], t1["id"])))
    b = Path(svc._repo_for(proj, svc.store.load_ticket(p["id"], t2["id"])))
    shared = Path(svc._repo_for(proj))
    assert a != b, "两张独享工单不能共用一份目录"
    assert a.name == f"work-{t1['id']}" and b.name == f"work-{t2['id']}"
    assert shared.name == "work"
    for d in (a, b, shared):
        assert (d / ".git").exists(), f"{d} 应该是一份真实的 git 工作副本"


def test_workcopy_off_ignores_flag(svc, repo):
    p = svc.create_project({"id": "p_nocopy", "name": "原地项目", "repo": repo,
                            "workCopy": False, "baseBranch": "master"})
    t = svc.create_ticket(p["id"], {"title": "原地改", "acceptance": ["能跑"],
                                    "ownWork": True})
    proj = svc.store.load_project(p["id"])
    tk = svc.store.load_ticket(p["id"], t["id"])
    assert svc._own_work(proj, tk) is False
    assert svc._repo_for(proj, tk) == repo, "关掉工作副本时只能在用户仓库里干活"


def test_work_key_sanitised(svc):
    key = FactoryService._work_key({"id": "../../etc"})
    assert key.startswith(".._.._etc") and "/" not in key
    assert "/" not in FactoryService._work_key({"id": "a/b"})
    assert FactoryService._work_key({"id": ""}).startswith("t")
    assert FactoryService._work_key({"id": ".."}).startswith("..")


def test_delete_removes_own_dir(svc, repo):
    p, t = _mk(svc, repo, own=True)
    d = Path(svc._repo_for(svc.store.load_project(p["id"]),
                           svc.store.load_ticket(p["id"], t["id"])))
    assert d.exists()
    svc.delete_ticket(p["id"], t["id"])
    assert not d.exists(), "删单要把它自己那份目录一起收掉"
    # 共用目录不能被误删
    svc2 = FactoryService(svc.store.root)
    proj = svc2.store.load_project(p["id"])
    assert Path(svc2._repo_for(proj)).name == "work"


def test_cannot_flip_after_run(svc, repo):
    p, t = _mk(svc, repo, own=False)
    tk = svc.store.load_ticket(p["id"], t["id"])
    tk["attempts"] = [1]
    svc.store.save_ticket(tk)
    with pytest.raises(Exception) as ei:
        svc.update_ticket(p["id"], t["id"], {"ownWork": True})
    assert getattr(ei.value, "code", "") == "ticket_has_runs"


def test_can_flip_before_first_run(svc, repo):
    p, t = _mk(svc, repo, own=False)
    out = svc.update_ticket(p["id"], t["id"], {"ownWork": True})
    assert out["ownWork"] is True


def _pretend_running(svc, pid, tid):
    tk = svc.store.load_ticket(pid, tid)
    tk["status"] = "implementing"
    tk["attempt"] = 1
    svc.store.save_ticket(tk)
    svc._alive = lambda *a, **k: True  # 判活直接给真，不依赖心跳文件


def test_shared_tickets_still_serial(svc, repo):
    p, t1 = _mk(svc, repo, own=False)
    t2 = _ticket(svc, p, False, "另一张共用")
    _pretend_running(svc, p["id"], t1["id"])
    assert svc._project_busy(p["id"], t2["id"]) == t1["id"], "两份共用同一目录，必须排队"


def test_own_tickets_run_in_parallel(svc, repo):
    p, t1 = _mk(svc, repo, own=True)
    t2 = _ticket(svc, p, True, "另一张独立")
    _pretend_running(svc, p["id"], t1["id"])
    _pretend_running(svc, p["id"], t2["id"])
    assert svc._project_busy(p["id"], t2["id"]) == "", "各用各的目录不该互相排队"


def test_mixed_own_and_shared_do_not_block(svc, repo):
    p, t1 = _mk(svc, repo, own=False)
    t2 = _ticket(svc, p, True, "独立的那张")
    _pretend_running(svc, p["id"], t1["id"])
    assert svc._project_busy(p["id"], t2["id"]) == "", "独立的单不跟共用的抢目录"
    _pretend_running(svc, p["id"], t2["id"])
    assert svc._project_busy(p["id"], t1["id"]) == "", "共用的单也不该被独立的挡住"


def test_unknown_ticket_blocks_conservatively(svc, repo):
    """查不到这张单时按共用算：宁可排队，也别让两份活写进同一个目录。"""
    p, t1 = _mk(svc, repo, own=False)
    _pretend_running(svc, p["id"], t1["id"])
    assert svc._project_busy(p["id"], "t_not_exist") == t1["id"]
    # 对方在自己目录里跑，就不该拦住别人
    t2 = _ticket(svc, p, True, "独立")
    _pretend_running(svc, p["id"], t2["id"])
    tk = svc.store.load_ticket(p["id"], t1["id"])
    tk["status"] = "ready_to_merge"
    svc.store.save_ticket(tk)
    assert svc._project_busy(p["id"], "t_not_exist") == ""
