"""代码视图接口：文件树、单文件补丁、完整文件内容；以及门禁完整日志落盘。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from autoloop.factory.service import FactoryError, FactoryService


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t.t", *args],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr or proc.stdout)
    return proc.stdout.strip()


def _repo(tmp: Path) -> Path:
    repo = tmp / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return repo


def _runner(prompt, cwd, job_id, cancel=None):
    if job_id.startswith("factory_review_"):
        return {"ok": True, "output": json.dumps({"verdict": "approve", "comments": []})}
    if "_analysis_" in job_id or "_design_" in job_id:
        return {"ok": True, "output": "- 改 app.py\n"}
    Path(cwd, "app.py").write_text("print('v2')\nprint('more')\n", encoding="utf-8")
    return {"ok": True, "output": "改了 app.py"}


def _svc(tmp: Path, checks=None) -> FactoryService:
    return FactoryService(tmp / "f", python_venv=sys.executable, agent_runner=_runner)


def _run_to_dev(tmp: Path, svc: FactoryService, repo: Path) -> tuple[str, int]:
    svc.create_project({"id": "p1", "name": "p", "repo": str(repo), "checks": checks_of(),
                        "workCopy": False})
    svc.create_ticket("p1", {"id": "t1", "title": "改 app", "brief": "b", "acceptance": ["a"]})
    svc.start_attempt("p1", "t1")
    _wait(svc, "t1")
    svc.stage_gate("p1", "t1", "approve", note="ok")
    _wait(svc, "t1")
    svc.stage_gate("p1", "t1", "approve", note="ok")
    ticket = _wait(svc, "t1")
    dev = [a for a in svc.get_ticket("p1", "t1")["attempts"] if a["stage"] == "dev"][0]
    return ticket["id"], dev["attempt"]


def checks_of():
    return [{"id": "C1", "type": "command", "cmd": "true", "target": "退出码 0"}]


def _wait(svc: FactoryService, tid: str, timeout: float = 60.0) -> dict:
    import time
    end = time.time() + timeout
    while time.time() < end:
        t = svc.get_ticket("p1", tid)["ticket"]
        if t["status"] not in {"implementing", "ci_running", "reviewing", "queued"}:
            return t
        time.sleep(0.1)
    raise AssertionError("超时")


def test_tree_lists_changed_file_with_counts(tmp_path: Path):
    repo = _repo(tmp_path)
    svc = _svc(tmp_path)
    tid, n = _run_to_dev(tmp_path, svc, repo)
    tree = svc.ticket_tree("p1", tid, n)
    paths = [f["path"] for f in tree["files"]]
    assert paths == ["app.py"]
    assert tree["files"][0]["add"] == 2      # 两行都是新增
    assert tree["commit"]


def test_file_returns_full_content_of_that_commit(tmp_path: Path):
    repo = _repo(tmp_path)
    svc = _svc(tmp_path)
    tid, n = _run_to_dev(tmp_path, svc, repo)
    got = svc.ticket_file("p1", tid, "app.py", n)
    assert "v2" in got["text"] and "more" in got["text"]
    assert got["ref"] == "commit"
    # 基线没被改：看代码不应影响仓库
    assert "v1" in (repo / "app.py").read_text(encoding="utf-8")


def test_diff_returns_only_that_file(tmp_path: Path):
    repo = _repo(tmp_path)
    svc = _svc(tmp_path)
    tid, n = _run_to_dev(tmp_path, svc, repo)
    got = svc.ticket_diff("p1", tid, "app.py", n)
    assert "diff --git" in got["text"]
    assert "print('v2')" in got["text"]
    with pytest.raises(FactoryError):
        svc.ticket_diff("p1", tid, "nope.py", n)


@pytest.mark.parametrize("bad", ["../secret", "/etc/passwd", "C:/windows/x", "a/../../b", ""])
def test_path_traversal_is_rejected(tmp_path: Path, bad: str):
    repo = _repo(tmp_path)
    svc = _svc(tmp_path)
    tid, n = _run_to_dev(tmp_path, svc, repo)
    with pytest.raises(FactoryError):
        svc.ticket_file("p1", tid, bad, n)


def test_binary_file_is_refused(tmp_path: Path):
    repo = _repo(tmp_path)
    (repo / "logo.bin").write_bytes(b"\x00\x01\x02PNG")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "bin")

    def runner(prompt, cwd, job_id, cancel=None):
        if job_id.startswith("factory_review_"):
            return {"ok": True, "output": json.dumps({"verdict": "approve", "comments": []})}
        if "_analysis_" in job_id or "_design_" in job_id:
            return {"ok": True, "output": "doc"}
        Path(cwd, "logo.bin").write_bytes(b"\x00\x01\x02PNG2")
        return {"ok": True, "output": "改了二进制"}

    svc = FactoryService(tmp_path / "f", python_venv=sys.executable, agent_runner=runner)
    tid, n = _run_to_dev(tmp_path, svc, repo)
    with pytest.raises(FactoryError) as err:
        svc.ticket_file("p1", tid, "logo.bin", n)
    assert err.value.code == "binary_file"


def test_secret_values_are_masked(tmp_path: Path):
    repo = _repo(tmp_path)
    (repo / ".env").write_text("API_KEY=abcd1234\nDEBUG=true\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "env")

    def runner(prompt, cwd, job_id, cancel=None):
        if job_id.startswith("factory_review_"):
            return {"ok": True, "output": json.dumps({"verdict": "approve", "comments": []})}
        if "_analysis_" in job_id or "_design_" in job_id:
            return {"ok": True, "output": "doc"}
        Path(cwd, ".env").write_text("API_KEY=abcd1234\nDEBUG=false\n", encoding="utf-8")
        return {"ok": True, "output": "改了 env"}

    svc = FactoryService(tmp_path / "f", python_venv=sys.executable, agent_runner=runner)
    tid, n = _run_to_dev(tmp_path, svc, repo)
    got = svc.ticket_file("p1", tid, ".env", n)
    assert "abcd1234" not in got["text"]
    assert "******" in got["text"]


def test_checks_log_keeps_full_output(tmp_path: Path):
    """卡片里只有尾巴，完整输出要能翻——失败时全靠它。"""
    repo = _repo(tmp_path)
    check = {"id": "C1", "type": "command",
             "cmd": 'python3 -c "print(\'line-%02d\' % 0); [print(\'line-%02d\' % i) for i in range(1,300)]"',
             "target": "退出码 0"}
    svc = FactoryService(tmp_path / "f", python_venv=sys.executable, agent_runner=_runner)
    svc.create_project({"id": "p1", "name": "p", "repo": str(repo), "checks": [check],
                        "workCopy": False})
    svc.create_ticket("p1", {"id": "t1", "title": "x", "brief": "b", "acceptance": ["a"]})
    svc.start_attempt("p1", "t1")
    _wait(svc, "t1")
    svc.stage_gate("p1", "t1", "approve", note="ok")
    _wait(svc, "t1")
    svc.stage_gate("p1", "t1", "approve", note="ok")
    _wait(svc, "t1")
    dev = [a for a in svc.get_ticket("p1", "t1")["attempts"] if a["stage"] == "test"][0]
    log = svc.store.attempt_dir("p1", "t1", dev["attempt"]) / "checks.log"
    assert log.is_file()
    text = log.read_text(encoding="utf-8")
    assert "line-00" in text and "line-299" in text
    # 卡片里那截是短的，全文在文件里
    assert len(text) > len(str(dev.get("ci", {}).get("output") or ""))


def test_detect_workspaces_rejects_missing_repo(tmp_path: Path):
    svc = _svc(tmp_path)
    with pytest.raises(FactoryError):
        svc.detect_workspaces(str(tmp_path / "nope"))
    with pytest.raises(FactoryError):
        svc.detect_workspaces("")


def test_project_keeps_workspaces_and_drops_junk(tmp_path: Path):
    repo = _repo(tmp_path)
    svc = _svc(tmp_path)
    svc.create_project({"id": "p1", "name": "p", "repo": str(repo), "checks": checks_of(),
                        "workspaces": [
                            {"path": "code/a", "name": "a", "runCmd": "mvn -f code/a/pom.xml test"},
                            {"path": "../evil", "name": "bad"},
                            {"path": "/abs", "name": "bad2"},
                            "not a dict",
                        ]})
    ws = svc.store.load_project("p1")["workspaces"]
    assert [w["path"] for w in ws] == ["code/a"]


def _ticket_with_checks_log(tmp_path: Path):
    repo = _repo(tmp_path)
    svc = _svc(tmp_path)
    folder = svc.store.attempt_dir("p1", "t1", 1)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "attempt.json").write_text(
        json.dumps({"attempt": 1, "stage": "test", "status": "done",
                    "commit": "", "changes": [], "started_at": "2026-01-01T00:00:00"}) + "\n",
        encoding="utf-8")
    (folder / "checks.log").write_text(
        "===== C1 pass · 退出码 0\n"
        "[INFO] BUILD SUCCESS\n"
        "\n"
        "===== C2 fail · 退出码 1\n"
        "[ERROR] /repo/A.java:[12,5] cannot find symbol\n"
        "[ERROR] Re-run Maven with -e\n"
        "\n", encoding="utf-8")
    svc.create_project({"id": "p1", "name": "p", "repo": str(repo), "workCopy": False})
    svc.create_ticket("p1", {"id": "t1", "title": "x", "brief": "b", "acceptance": ["a"]})
    return svc


def test_gate_log_returns_every_section(tmp_path: Path):
    svc = _ticket_with_checks_log(tmp_path)
    out = svc.ticket_gate_log("p1", "t1", 1)
    assert out["source"] == "checks.log"
    assert [s["id"] for s in out["sections"]] == ["C1", "C2"]
    assert "BUILD SUCCESS" in out["text"] and "cannot find symbol" in out["text"]


def test_gate_log_can_pick_one_check(tmp_path: Path):
    svc = _ticket_with_checks_log(tmp_path)
    out = svc.ticket_gate_log("p1", "t1", 1, "C2")
    assert "cannot find symbol" in out["text"]
    # 故意的：真正的编译错误被 [ERROR] Re-run Maven 盖住了，全文里两条都在，能自己判
    assert "Re-run Maven" in out["text"]
    assert "BUILD SUCCESS" not in out["text"]


def test_gate_log_falls_back_to_verify_log(tmp_path: Path):
    svc = _ticket_with_checks_log(tmp_path)
    folder = svc.store.attempt_dir("p1", "t1", 1)
    (folder / "checks.log").unlink()
    (folder / "verify.log").write_text("Traceback ...\n", encoding="utf-8")
    out = svc.ticket_gate_log("p1", "t1", 1)
    assert out["source"] == "verify.log" and "Traceback" in out["text"]


def test_gate_log_missing_is_404(tmp_path: Path):
    repo = _repo(tmp_path)
    svc = _svc(tmp_path)
    svc.create_project({"id": "p1", "name": "p", "repo": str(repo), "workCopy": False})
    svc.create_ticket("p1", {"id": "t1", "title": "x", "brief": "b", "acceptance": ["a"]})
    folder = svc.store.attempt_dir("p1", "t1", 1)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "attempt.json").write_text(json.dumps({"attempt": 1, "stage": "dev"}), encoding="utf-8")
    with pytest.raises(FactoryError) as exc:
        svc.ticket_gate_log("p1", "t1", 1)
    assert exc.value.status == 404


def test_project_keeps_ref_material(tmp_path: Path):
    repo = _repo(tmp_path)
    svc = _svc(tmp_path)
    svc.create_project({"id": "p1", "name": "p", "repo": str(repo),
                        "refPaths": ["docs/design", "../evil", "/abs"],
                        "refNote": "  先看接口约定  "})
    p = svc.store.load_project("p1")
    assert p["refPaths"] == ["docs/design"]
    assert p["refNote"] == "先看接口约定"


def test_ref_material_lands_in_prompts(tmp_path: Path):
    repo = _repo(tmp_path)
    svc = _svc(tmp_path)
    svc.create_project({"id": "p1", "name": "p", "repo": str(repo),
                        "refPaths": ["docs/design"], "refNote": "只看接口那节"})
    svc.create_ticket("p1", {"id": "t1", "title": "x", "brief": "b", "acceptance": ["a"]})
    project = svc.store.load_project("p1")
    ticket = svc.store.load_ticket("p1", "t1")
    doc = svc._doc_prompt(ticket, project, "analysis", 1)
    impl = svc._impl_prompt(ticket, project, 1)
    for text in (doc, impl):
        assert "docs/design" in text and "只看接口那节" in text
        assert "不要全仓扫" in text
