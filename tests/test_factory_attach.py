"""工单附件：落盘、列表、删除、提示词带上附件事实、不落进用户仓库。"""

from __future__ import annotations

import io
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from autoloop.factory import attach
from autoloop.factory.service import FactoryService


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t.t", *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr or proc.stdout)
    return proc.stdout.strip()


class _Upload:
    """冒充 werkzeug FileStorage：只要有 filename 和 stream 就够了。"""

    def __init__(self, filename: str, data: bytes):
        self.filename = filename
        self.stream = io.BytesIO(data)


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


def _svc(tmp_path: Path, repo: Path, seen: dict | None = None) -> FactoryService:
    seen = seen if seen is not None else {}

    def run(prompt: str, cwd: str, job_id: str) -> dict:
        seen.setdefault("prompts", []).append((job_id, prompt))
        if "_analysis_" in job_id or "_design_" in job_id:
            return {"ok": True, "output": "- 需求：产出 notes.md\n"}
        if job_id.startswith("factory_review_"):
            return {"ok": True, "output": json.dumps({"verdict": "approve", "comments": ["ok"]})}
        return {"ok": True, "output": "done", "session": "s1"}

    svc = FactoryService(tmp_path / "factory", python_venv=sys.executable,
                         agent_runner=run)
    svc.create_project({"id": "p1", "name": "demo", "repo": str(repo), "checks": [CHECK]})
    svc.create_ticket("p1", {"id": "t1", "title": "写文档", "brief": "随便写点",
                             "acceptance": ["notes.md 存在"]})
    return svc


def _wait(svc: FactoryService, pid: str, tid: str, timeout: float = 90.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        ticket = svc.get_ticket(pid, tid)["ticket"]
        if ticket["status"] not in {"implementing", "ci_running", "reviewing", "queued"}:
            return ticket
        time.sleep(0.2)
    raise AssertionError("工单在超时时间内没有结束")


def test_upload_lands_in_ticket_dir_not_repo(tmp_path: Path, repo: Path):
    svc = _svc(tmp_path, repo)
    res = svc.add_ticket_attachments("p1", "t1", [_Upload("需求.md", "一条需求".encode())])
    assert res["saved"] == ["需求.md"]
    assert res["failed"] == []
    folder = Path(res["dir"])
    assert folder == svc.store.attach_dir("p1", "t1")
    assert (folder / "需求.md").is_file()
    # 关键：不能落进用户仓库，否则下一轮 git add -A 会把它提交进分支
    assert not (repo / "attachments").exists()
    assert _git(repo, "status", "--porcelain") == ""

    rows = svc.ticket_attachments("p1", "t1")["attachments"]
    assert [r["name"] for r in rows] == ["需求.md"]
    assert rows[0]["size"] > 0


def test_bad_file_name_is_stripped(tmp_path: Path, repo: Path):
    svc = _svc(tmp_path, repo)
    res = svc.add_ticket_attachments("p1", "t1", [_Upload("../../evil.txt", b"x")])
    assert res["saved"] == ["evil.txt"]
    assert (Path(res["dir"]) / "evil.txt").is_file()
    assert not (Path(res["dir"]).parent / "evil.txt").exists()


def test_remove_and_missing(tmp_path: Path, repo: Path):
    svc = _svc(tmp_path, repo)
    svc.add_ticket_attachments("p1", "t1", [_Upload("a.txt", b"a")])
    res = svc.remove_ticket_attachment("p1", "t1", "a.txt")
    assert res["attachments"] == []
    with pytest.raises(Exception):
        svc.remove_ticket_attachment("p1", "t1", "a.txt")


def test_empty_upload_and_unknown_ticket(tmp_path: Path, repo: Path):
    svc = _svc(tmp_path, repo)
    with pytest.raises(Exception) as err:
        svc.add_ticket_attachments("p1", "t1", [])
    assert "没收到文件" in str(err.value) or "没" in str(err.value)
    with pytest.raises(Exception):
        svc.add_ticket_attachments("p1", "nope", [_Upload("a.txt", b"a")])
    with pytest.raises(Exception):
        svc.ticket_attachments("p1", "nope")


def test_deleting_ticket_removes_attachments(tmp_path: Path, repo: Path):
    svc = _svc(tmp_path, repo)
    folder = Path(svc.add_ticket_attachments("p1", "t1", [_Upload("a.txt", b"a")])["dir"])
    folder.mkdir(parents=True, exist_ok=True)
    assert folder.is_dir()
    svc.delete_ticket("p1", "t1")
    assert not folder.exists()


def test_prompt_carries_attachment_facts(tmp_path: Path, repo: Path):
    seen: dict = {}
    svc = _svc(tmp_path, repo, seen)
    svc.add_ticket_attachments("p1", "t1", [_Upload("uv-需求.csv", b"a,b\n1,2")])
    svc.start_attempt("p1", "t1")
    _wait(svc, "p1", "t1")
    prompt = seen["prompts"][0][1]
    assert "工单附件" in prompt
    assert "uv-需求.csv" in prompt
    assert str(svc.store.attach_dir("p1", "t1")) in prompt
    # 落盘的留证也要带上，页面上「看提示词」看到的就是实际发出去的那份
    saved = svc.ticket_prompts("p1", "t1")["prompts"][0]["items"][0]["text"]
    assert saved == prompt


def test_no_attachment_no_noise(tmp_path: Path, repo: Path):
    seen: dict = {}
    svc = _svc(tmp_path, repo, seen)
    svc.start_attempt("p1", "t1")
    _wait(svc, "p1", "t1")
    assert "工单附件" not in seen["prompts"][0][1]


def test_note_swallows_broken_dir(tmp_path: Path, repo: Path, monkeypatch):
    svc = _svc(tmp_path, repo)

    def boom(*_a, **_k):
        raise OSError("盘坏了")

    monkeypatch.setattr(attach, "note", boom)
    assert svc._attach_note("p1", "t1") == ""
    # 附件坏了不能拦执行：这一轮照样跑完
    svc.start_attempt("p1", "t1")
    assert _wait(svc, "p1", "t1")["status"] in {"awaiting_gate", "blocked", "changes_requested"}
