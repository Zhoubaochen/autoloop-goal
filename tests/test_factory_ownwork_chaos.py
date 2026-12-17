"""工单独立目录的混沌测试：撞名、穿越、半成品目录、删项目、回收站、开关切换。"""
import subprocess
from pathlib import Path

import pytest

from autoloop.factory.gitops import GitError
from autoloop.factory.service import FactoryService


def _git(path):
    def run(*a):
        return subprocess.run(["git", *a], cwd=path, check=True,
                              capture_output=True, text=True)
    return run


def _repo(path):
    path.mkdir(parents=True, exist_ok=True)
    run = _git(path)
    run("init", "-q", "-b", "master")
    run("config", "user.email", "t@example.com")
    run("config", "user.name", "t")
    (path / "a.txt").write_text("1\n", encoding="utf-8")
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
    return _repo(tmp_path / "repo")


def _proj(svc, repo, **kw):
    body = {"id": "p1", "name": "p1", "repo": repo, "baseBranch": "master"}
    body.update(kw)
    return svc.create_project(body)


def _t(svc, pid, tid, own=True):
    """直接写票，好构造脏 id（正常入口是自动生成 t_xxx）。"""
    tk = {"id": tid, "project": pid, "title": tid, "brief": "", "acceptance": ["x"],
          "ownWork": own, "status": "todo", "attempts": [], "attempt": 0,
          "human_review": {}, "merge": {}, "created_at": "2026-01-01T00:00:00",
          "updated_at": "2026-01-01T00:00:00", "author": "t"}
    svc.store.save_ticket(tk)
    return svc.store.load_ticket(pid, tid)


def test_weird_ids_never_reach_disk(svc, repo):
    """脏 id 在进库那一步就该被拦住，别等拼到目录名上才防。"""
    p = _proj(svc, repo)
    for tid in ["../../etc/x", "a/../../b", "..", "con:t", "名字 带空格"]:
        with pytest.raises(ValueError):
            _t(svc, p["id"], tid)


def test_work_key_still_safe_if_called_directly(svc, repo):
    """就算绕过库直接算目录名（老数据、手改文件），也不能跑出项目目录。"""
    p = _proj(svc, repo)
    root = Path(svc.store.project_dir(p["id"])).resolve()
    for tid in ["../../etc/x", "a/b", "..", ".", "", "con:t"]:
        key = svc._work_key({"id": tid})
        assert "/" not in key and "\\" not in key and key not in ("", ".", "..")
        assert (root / f"work-{key}").parent.resolve() == root


def test_long_ids_do_not_collide(svc, repo):
    p = _proj(svc, repo)
    # 两条都不超 64 字符上限，但前 60 位一样：截断后必须还能分开
    t1 = _t(svc, p["id"], "t" + "a" * 62)
    t2 = _t(svc, p["id"], "t" + "a" * 61 + "b")
    assert svc._repo_for(p, t1) != svc._repo_for(p, t2)


def test_copy_shares_objects(svc, repo):
    p = _proj(svc, repo)
    tk = _t(svc, p["id"], "t_share")
    d = Path(svc._repo_for(p, tk))
    alt = d / ".git" / "objects" / "info" / "alternates"
    assert alt.is_file(), "应该是 --shared 副本，不该把历史再搬一份"
    assert str(Path(repo).resolve()) in alt.read_text(encoding="utf-8")


def test_repeat_call_idempotent(svc, repo):
    p = _proj(svc, repo)
    tk = _t(svc, p["id"], "t_idem")
    d1 = svc._repo_for(p, tk)
    marker = Path(d1) / "marker.txt"
    marker.write_text("keep", encoding="utf-8")
    d2 = svc._repo_for(p, tk)
    assert d1 == d2 and marker.exists(), "第二次不该重建目录"


def test_half_baked_dir_is_reported(svc, repo):
    """目录在但不是 git 仓库（比如复制到一半被打断）：要报错，别静默复用。"""
    p = _proj(svc, repo)
    tk = _t(svc, p["id"], "t_half")
    bad = svc.store.project_dir(p["id"]) / f"work-{svc._work_key(tk)}"
    bad.mkdir(parents=True)
    (bad / "junk.txt").write_text("x", encoding="utf-8")
    with pytest.raises(GitError):
        svc._repo_for(p, tk)


def test_missing_base_branch_fails_loud(svc, repo):
    p = _proj(svc, repo)
    p["baseBranch"] = "no-such-branch"
    svc.store.save_project(p)
    tk = _t(svc, p["id"], "t_nobase")
    with pytest.raises(GitError):
        svc._repo_for(svc.store.load_project(p["id"]), tk)


def test_project_without_repo_is_a_noop(svc, repo):
    """project 上仓库被清空（老数据 / 手改 json）：别抛，返回空串让上层走阻塞分支。"""
    p = _proj(svc, repo)
    tk = _t(svc, p["id"], "t_bare")
    p["repo"] = ""
    assert svc._repo_for(p, tk) == ""


def test_delete_project_takes_dirs(svc, repo):
    p = _proj(svc, repo)
    tk = _t(svc, p["id"], "t_del")
    d = Path(svc._repo_for(p, tk))
    assert d.is_dir()
    svc.delete_project(p["id"])
    assert not d.exists()


def test_trash_restore_recreates_on_demand(svc, repo):
    p = _proj(svc, repo)
    tk = _t(svc, p["id"], "t_trash")
    d = Path(svc._repo_for(p, tk))
    out = svc.delete_ticket(p["id"], tk["id"])
    assert not d.exists()
    token = out.get("trash") or out.get("token")
    assert token, f"删单没给回收站 token：{out}"
    svc.restore_trash(token)
    back = svc.store.load_ticket(p["id"], tk["id"])
    assert back and d.exists() is False
    d2 = Path(svc._repo_for(svc.store.load_project(p["id"]), back))
    assert d2.is_dir() and (d2 / ".git").exists(), "恢复后要能重新把目录建起来"


def test_workcopy_toggle_after_creation(svc, repo):
    """项目先关着工作副本建单，之后打开开关：路径要跟着变，且不留残留。"""
    p = _proj(svc, repo, workCopy=False)
    tk = _t(svc, p["id"], "t_toggle")
    assert svc._repo_for(svc.store.load_project(p["id"]), tk) == repo
    p2 = svc.store.load_project(p["id"])
    p2["workCopy"] = True
    svc.store.save_project(p2)
    d = Path(svc._repo_for(svc.store.load_project(p["id"]), tk))
    assert d.name.startswith("work-") and d.is_dir()


def test_own_flag_survives_reload(svc, repo):
    p = _proj(svc, repo)
    tk = _t(svc, p["id"], "t_flag", own=True)
    assert svc.store.load_ticket(p["id"], tk["id"])["ownWork"] is True
    listed = [x for x in svc.get_project(p["id"])["tickets"] if x["id"] == "t_flag"][0]
    assert listed["ownWork"] is True


def test_shared_work_untouched_by_own_tickets(svc, repo):
    """独立目录建起来后，项目共用目录该是干净的、没被顺带初始化。"""
    p = _proj(svc, repo)
    for tid in ("t_a", "t_b"):
        svc._repo_for(p, _t(svc, p["id"], tid))
    shared = svc.store.project_dir(p["id"]) / "work"
    assert not shared.exists(), "没人用共用目录，就不该凭空建出来"


def test_concurrent_first_run_clones_once(svc, repo):
    """开工和合并可能同时撞上「目录还没建」，别两个线程同时 clone 到同一路径。"""
    import threading

    p = _proj(svc, repo)
    tk = _t(svc, p["id"], "t_race")
    out, errs = [], []
    gate = threading.Barrier(6)

    def go():
        gate.wait()
        try:
            out.append(svc._repo_for(p, tk))
        except Exception as exc:  # noqa: BLE001
            errs.append(exc)

    ths = [threading.Thread(target=go) for _ in range(6)]
    [t.start() for t in ths]
    [t.join() for t in ths]
    assert not errs, f"并发建同一份目录炸了：{errs[:2]}"
    assert len(set(out)) == 1
    assert (Path(out[0]) / ".git").exists()
