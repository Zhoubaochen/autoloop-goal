"""阶段内轮次：提示词说「本段第几轮」，不再拿工单全局流水号冒充。"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from autoloop.factory.service import FactoryService


@pytest.fixture()
def svc(tmp_path: Path) -> FactoryService:
    (tmp_path / "factory").mkdir()
    return FactoryService(tmp_path / "factory")


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    subprocess.run(["git", "-C", str(path), "init", "-q", "-b", "master"], check=True)
    (path / "a.txt").write_text("1\n", encoding="utf-8")
    for a in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t",
                               "commit", "-qm", "init"]):
        subprocess.run(["git", "-C", str(path), *a], check=True)
    return path


def _ticket(svc, repo):
    svc.create_project({"id": "p1", "name": "p1", "repo": str(repo),
                        "baseBranch": "master", "workCopy": False})
    tk = {"id": "t1", "project": "p1", "title": "加记住我", "brief": "b",
          "acceptance": ["勾选可用"], "ownWork": False, "status": "ready",
          "attempts": [], "attempt": 0, "human_review": {}, "merge": {},
          "created_at": "2026-01-01T00:00:00", "updated_at": "2026-01-01T00:00:00"}
    svc.store.save_ticket(tk)
    for n, stage in enumerate(["analysis", "design", "dev", "dev", "test", "dev"], 1):
        svc.store.save_attempt("p1", "t1", n, {"attempt": n, "stage": stage, "status": "ok"})
    return svc.store.load_ticket("p1", "t1")


def test_stage_round_counts_within_stage(svc, repo):
    _ticket(svc, repo)
    assert svc._stage_round("p1", "t1", "dev", 3) == 1
    assert svc._stage_round("p1", "t1", "dev", 4) == 2
    assert svc._stage_round("p1", "t1", "dev", 6) == 3
    assert svc._stage_round("p1", "t1", "test", 5) == 1
    assert svc._stage_round("p1", "t1", "analysis", 1) == 1


def test_stage_round_ignores_later_rounds(svc, repo):
    """算某一轮的序号时，只看它之前（含它自己）的同段轮次，后面的不算。"""
    _ticket(svc, repo)
    assert svc._stage_round("p1", "t1", "dev", 3) == 1   # 第 4、6 轮是之后的事
    assert svc._stage_round("p1", "t1", "analysis", 2) == 1


def test_stage_round_unknown_stage_is_one(svc, repo):
    _ticket(svc, repo)
    assert svc._stage_round("p1", "t1", "merge", 6) == 1


def test_impl_prompt_says_stage_round(svc, repo):
    tk = _ticket(svc, repo)
    proj = svc.store.load_project("p1")
    prompt = svc._impl_prompt(tk, proj, 6)
    assert "「开发」段" in prompt
    assert "本段第 3 轮" in prompt
    assert "工单累计第 6 次" in prompt


def test_doc_prompt_says_stage_round(svc, repo):
    tk = _ticket(svc, repo)
    proj = svc.store.load_project("p1")
    prompt = svc._doc_prompt(tk, proj, "analysis", 1)
    assert "本段第 1 轮" in prompt and "工单累计第 1 次" in prompt
