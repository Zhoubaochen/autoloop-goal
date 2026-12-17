"""各阶段产出物要能在页面上回看：analysis.md / design.md / diff.patch / 测试证据。"""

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


CHECK = {"id": "C1", "type": "command", "cmd": "exit 0", "target": "exit0"}
DOC = "- 需求：产出 notes.md，写清楚要做什么\n"


def _runner():
    def run(prompt: str, cwd: str, job_id: str) -> dict:
        if "_analysis_" in job_id or "_design_" in job_id:
            return {"ok": True, "output": DOC}
        if job_id.startswith("factory_review_"):
            return {"ok": True, "output": json.dumps({"verdict": "approve", "comments": ["ok"]})}
        return {"ok": True, "output": "done", "session": "s1"}
    return run


def _wait(svc: FactoryService, pid: str, tid: str, timeout: float = 90.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        ticket = svc.get_ticket(pid, tid)["ticket"]
        if ticket["status"] not in {"implementing", "ci_running", "reviewing", "queued"}:
            return ticket
        time.sleep(0.2)
    raise AssertionError("工单在超时时间内没有结束")


def _svc(tmp_path: Path, repo: Path) -> FactoryService:
    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable,
                         agent_runner=_runner())
    svc.create_project({"id": "p1", "name": "demo", "repo": str(repo), "checks": [CHECK]})
    return svc


def test_analysis_artifact_is_readable(tmp_path: Path, repo: Path):
    svc = _svc(tmp_path, repo)
    svc.create_ticket("p1", {"id": "t1", "title": "写文档", "brief": "随便写点",
                             "acceptance": ["notes.md 存在"]})
    svc.start_attempt("p1", "t1")
    _wait(svc, "p1", "t1")

    rounds = svc.ticket_outputs("p1", "t1")["outputs"]
    assert [r["attempt"] for r in rounds] == [1]
    names = [i["name"] for i in rounds[0]["items"]]
    assert "analysis.md" in names
    item = next(i for i in rounds[0]["items"] if i["name"] == "analysis.md")
    assert item["text"].strip() == DOC.strip()
    assert item["size"] == len(item["text"].encode("utf-8"))


def test_outputs_skip_runtime_files_and_binary(tmp_path: Path, repo: Path):
    svc = _svc(tmp_path, repo)
    svc.create_ticket("p1", {"id": "t1", "title": "t", "brief": "b", "acceptance": []})
    folder = svc.store.attempt_dir("p1", "t1", 1)
    svc.store.write_text(folder / "attempt.json", json.dumps({"attempt": 1, "stage": "dev"}))
    svc.store.write_text(folder / "diff.patch", "--- a\n+++ b\n")
    svc.store.write_text(folder / "heartbeat.json", "{}")
    svc.store.write_text(folder / "cancel.request", "")
    (folder / "logo.png").write_bytes(b"\x89PNG\x00\x00\x01")
    svc.store.write_text(folder / "attempt.json", json.dumps({"attempt": 1}))

    rounds = svc.ticket_outputs("p1", "t1", 1)["outputs"]
    names = [i["name"] for i in rounds[0]["items"]]
    assert names == ["diff.patch"]
    # 只看某一轮 / 不存在的轮次
    assert svc.ticket_outputs("p1", "t1", 2)["outputs"] == []


def test_outputs_truncate_huge_file(tmp_path: Path, repo: Path):
    svc = _svc(tmp_path, repo)
    svc.create_ticket("p1", {"id": "t1", "title": "t", "brief": "b", "acceptance": []})
    folder = svc.store.attempt_dir("p1", "t1", 1)
    svc.store.write_text(folder / "attempt.json", json.dumps({"attempt": 1, "stage": "test"}))
    svc.store.write_text(folder / "test.md", "x" * (FactoryService._OUTPUT_MAX + 50))

    item = svc.ticket_outputs("p1", "t1")["outputs"][0]["items"][0]
    assert item["truncated"] is True
    assert len(item["text"]) == FactoryService._OUTPUT_MAX
    assert item["size"] > FactoryService._OUTPUT_MAX


def test_outputs_route_and_page_entry():
    root = Path(__file__).resolve().parents[1]
    web = (root / "autoloop" / "factory" / "web.py").read_text(encoding="utf-8")
    html = (root / "autoloop" / "templates" / "factory.html").read_text(encoding="utf-8")
    assert '/tickets/<tid>/outputs' in web
    assert "openOutputs(" in html and "renderOutputsSheet" in html
    assert "ticket_outputs" in web
