"""重跑单条门禁检查：结果要回到门禁表上，不能只写日志。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from autoloop.factory.service import FactoryError, FactoryService


def _repo(tmp: Path) -> Path:
    repo = tmp / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], capture_output=True)
    (repo / "a.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], capture_output=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t.t",
                    "commit", "-m", "init"], capture_output=True)
    return repo


def _setup(tmp: Path, cmd: str = "true") -> tuple[FactoryService, dict]:
    svc = FactoryService(tmp / "f", python_venv=sys.executable,
                         agent_runner=lambda *a, **k: {"ok": True, "output": ""})
    repo = _repo(tmp)
    svc.create_project({"id": "p1", "name": "p", "repo": str(repo), "workCopy": False,
                        "checks": [{"id": "C1", "type": "command", "cmd": cmd,
                                    "target": "退出码 0"},
                                   {"id": "C2", "type": "command", "cmd": "true",
                                    "target": "退出码 0"}]})
    svc.create_ticket("p1", {"id": "t1", "title": "改 a", "acceptance": ["a"]})
    attempt = {"attempt": 1, "stage": "dev", "status": "done", "changes": ["a.txt"],
               "ci": {"status": "pass", "verdict": "2 条检查全部通过",
                      "checks": [{"id": "C1", "status": "pass", "observed": "ok"},
                                 {"id": "C2", "status": "pass", "observed": "ok"}]}}
    svc.store.save_attempt("p1", "t1", 1, attempt)
    return svc, attempt


def test_rerun_pass_updates_row(tmp_path: Path):
    svc, _ = _setup(tmp_path)
    out = svc.rerun_check("p1", "t1", "C1", 1)
    assert out["status"] == "pass" and out["exitCode"] == 0
    row = svc.store.read_attempt("p1", "t1", 1)
    assert row["ci"]["status"] == "pass"
    assert row["reruns"][-1]["id"] == "C1"
    log = svc.store.attempt_dir("p1", "t1", 1) / "rerun" / "C1.log"
    assert log.exists() and "exit=0" in log.read_text(encoding="utf-8")


def test_rerun_failure_flips_gate(tmp_path: Path):
    svc, _ = _setup(tmp_path)
    # 检查改成会失败的命令，重跑一次要能把整轮门禁拉红
    svc.update_project("p1", {"checks": [{"id": "C1", "type": "command",
                                          "cmd": "exit 3", "target": "退出码 0"},
                                         {"id": "C2", "type": "command", "cmd": "true",
                                          "target": "退出码 0"}]})
    out = svc.rerun_check("p1", "t1", "C1", 1)
    assert out["status"] == "fail" and out["exitCode"] == 3
    row = svc.store.read_attempt("p1", "t1", 1)
    assert row["ci"]["status"] == "fail"
    assert "C1" in row["ci"]["verdict"]
    assert [c["status"] for c in row["ci"]["checks"]] == ["fail", "pass"]


def test_rerun_unknown_check(tmp_path: Path):
    svc, _ = _setup(tmp_path)
    with pytest.raises(FactoryError) as err:
        svc.rerun_check("p1", "t1", "C9", 1)
    assert err.value.code == "check_missing"


def test_rerun_blocked_while_running(tmp_path: Path):
    svc, _ = _setup(tmp_path)
    ticket = svc.store.load_ticket("p1", "t1")
    ticket["status"] = "implementing"
    svc.store.save_ticket(ticket)
    with pytest.raises(FactoryError) as err:
        svc.rerun_check("p1", "t1", "C1", 1)
    assert err.value.code == "ticket_running"


def test_rerun_uses_scope_checks(tmp_path: Path):
    """工单定了工程，只能重跑这个工程的门禁，别的工程的编号不该被认。"""
    svc, _ = _setup(tmp_path)
    svc.update_project("p1", {"workspaces": [
        {"path": "code/a", "name": "a", "kind": "service", "stack": "maven",
         "checks": [{"id": "C1", "cmd": "true", "target": "退出码 0"}]},
        {"path": "code/b", "name": "b", "kind": "service", "stack": "maven",
         "checks": [{"id": "C1", "cmd": "false", "target": "退出码 0"}]},
    ]})
    svc.create_ticket("p1", {"id": "t2", "title": "改 code/a 的接口"})
    assert svc.store.load_ticket("p1", "t2")["scope"] == "code/a"
    svc.store.save_attempt("p1", "t2", 1, {"attempt": 1, "stage": "dev", "status": "done"})
    out = svc.rerun_check("p1", "t2", "code-a::C1", 1)
    assert out["status"] == "pass"


def test_rerun_keeps_observed_readable(tmp_path: Path):
    """没有输出的检查（test -f 这类）以前会把 observed 洗成空，表上只剩一个红点。"""
    svc, _ = _setup(tmp_path, cmd="test -f a.txt")
    svc.rerun_check("p1", "t1", "C1", 1)
    row = svc.store.read_attempt("p1", "t1", 1)
    hit = [c for c in row["ci"]["checks"] if c["id"] == "C1"][0]
    assert hit["observed"] == "退出码 0"
    svc.update_project("p1", {"checks": [{"id": "C1", "type": "command",
                                          "cmd": "test -f nope.txt", "target": "退出码 0"},
                                         {"id": "C2", "type": "command", "cmd": "true",
                                          "target": "退出码 0"}]})
    svc.rerun_check("p1", "t1", "C1", 1)
    row = svc.store.read_attempt("p1", "t1", 1)
    hit = [c for c in row["ci"]["checks"] if c["id"] == "C1"][0]
    assert hit["status"] == "fail" and hit["observed"] == "退出码 1"


def test_rerun_failure_downgrades_ticket_status(tmp_path: Path):
    """门禁被重跑拉红了，工单不能还挂着「可合并」。"""
    svc, _ = _setup(tmp_path)
    ticket = svc.store.load_ticket("p1", "t1")
    ticket["status"] = "ready_to_merge"
    svc.store.save_ticket(ticket)
    svc.update_project("p1", {"checks": [{"id": "C1", "type": "command",
                                          "cmd": "exit 3", "target": "退出码 0"},
                                         {"id": "C2", "type": "command", "cmd": "true",
                                          "target": "退出码 0"}]})
    svc.rerun_check("p1", "t1", "C1", 1)
    assert svc.store.load_ticket("p1", "t1")["status"] == "gate_failed"
    # 改回来再跑一次通过，状态回到可合并
    svc.update_project("p1", {"checks": [{"id": "C1", "type": "command",
                                          "cmd": "true", "target": "退出码 0"},
                                         {"id": "C2", "type": "command", "cmd": "true",
                                          "target": "退出码 0"}]})
    svc.rerun_check("p1", "t1", "C1", 1)
    assert svc.store.load_ticket("p1", "t1")["status"] == "ready_to_merge"


def test_gate_log_prefers_rerun_log(tmp_path: Path):
    """点完重跑再打开日志，看到的必须是重跑那份，不是上一轮的旧输出。"""
    svc, _ = _setup(tmp_path, cmd="echo hello-marker")
    svc.rerun_check("p1", "t1", "C1", 1)
    log = svc.ticket_gate_log("p1", "t1", 1, "C1")
    assert log["source"] == "rerun"
    assert "hello-marker" in log["text"] and "exit=0" in log["text"]
    # 要整轮日志时不走重跑那份
    (svc.store.attempt_dir("p1", "t1", 1) / "checks.log").write_text(
        "===== C1 pass 退出码 0\nfull-run-log\n", encoding="utf-8")
    other = svc.ticket_gate_log("p1", "t1", 1, "")
    assert other["source"] == "checks.log" and "full-run-log" in other["text"]
