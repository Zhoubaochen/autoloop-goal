"""文档保鲜段：测试通过后按本轮 diff 同步文档与注释，越界要把工单退回去。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from autoloop.factory.gitops import diff_worktree
from autoloop.factory.service import (
    DOC_FRESH_STAGE, DOC_STAGES, GATE_STAGES, STAGE_LABEL, STAGES, FactoryService,
    _normalise_doc_paths, next_stage,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t.t", *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr or proc.stdout)
    return proc.stdout.strip()


def test_stage_order_and_labels():
    assert STAGES == ("analysis", "design", "dev", "test", "docs", "merge")
    assert next_stage("test") == "docs"
    assert next_stage("docs") == "merge"
    assert next_stage("merge") == "merge"
    assert STAGE_LABEL["docs"] == "文档保鲜"
    # 保鲜段要真改文件，不能混进「只出文档」那两段，也不设人工闸门
    assert DOC_FRESH_STAGE == "docs"
    assert "docs" not in DOC_STAGES
    assert "docs" not in GATE_STAGES


def test_doc_paths_normalised():
    assert _normalise_doc_paths(["docs", "../etc", "/abs", "a/../b"]) == ["docs"]
    assert _normalise_doc_paths("docs, README.md") == ["docs", "README.md"]
    # 空值回落默认
    assert _normalise_doc_paths([]) == ["docs", "README.md"]
    assert _normalise_doc_paths("") == ["docs", "README.md"]


@pytest.fixture()
def svc(tmp_path: Path) -> FactoryService:
    return FactoryService(tmp_path, python_venv=sys.executable)


def test_project_field_defaults_and_update(svc: FactoryService, tmp_path: Path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    p = svc.create_project({"id": "p1", "name": "d", "repo": str(repo), "workCopy": False})
    assert p["docPaths"] == ["docs", "README.md"]
    svc.update_project("p1", {"docPaths": ["handbook"]})
    assert svc.get_project("p1")["docPaths"] == ["handbook"]
    # 传空等于回到默认，不能把配置清成空列表
    svc.update_project("p1", {"docPaths": []})
    assert svc.get_project("p1")["docPaths"] == ["docs", "README.md"]


def test_prompt_lists_paths_and_bounds(svc: FactoryService):
    project = {"repo": "C:/x", "docPaths": ["docs", "api.md"], "refPaths": []}
    ticket = {"project": "p1", "id": "t1", "title": "改接口", "brief": "说明", "acceptance": []}
    text = svc._docs_prompt(ticket, project, 3, "diff --git a/x b/x\n+code\n")
    assert "docs" in text and "api.md" in text
    assert "只允许改注释" in text
    assert "执行 git 命令" in text
    for head in ("## 改了哪些文档", "## 每条改动的依据", "## 判断为不需要改的地方及理由"):
        assert head in text


def test_scope_check_blocks_code_changes(svc: FactoryService):
    doc_paths = ["docs", "README.md"]
    # 只改文档
    ok, _, bad = svc._docs_scope_check(["docs/api.md"], doc_paths, "")
    assert ok and not bad
    # 根目录 md 也算文档
    ok, _, _ = svc._docs_scope_check(["CHANGELOG.md"], doc_paths, "")
    assert ok
    # 源码里只加注释：放行
    patch = (
        "diff --git a/autoloop/x.py b/autoloop/x.py\n"
        "--- a/autoloop/x.py\n+++ b/autoloop/x.py\n@@ -1,1 +1,2 @@\n"
        "+    # 这里补一句说明\n"
    )
    ok, _, _ = svc._docs_scope_check(["autoloop/x.py"], doc_paths, patch)
    assert ok
    # 源码里改逻辑：越界，并且理由里带路径
    patch_bad = (
        "diff --git a/autoloop/x.py b/autoloop/x.py\n"
        "--- a/autoloop/x.py\n+++ b/autoloop/x.py\n@@ -1,1 +1,2 @@\n"
        "+    value = 1\n"
    )
    ok, reason, bad = svc._docs_scope_check(["autoloop/x.py"], doc_paths, patch_bad)
    assert not ok and reason
    assert any("autoloop/x.py" in b for b in bad)


def test_diff_worktree_sees_untracked_files(tmp_path: Path):
    repo = tmp_path / "r2"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    (repo / "docs").mkdir()
    (repo / "docs" / "new.md").write_text("doc\n", encoding="utf-8")
    patch = diff_worktree(str(repo), "HEAD")
    assert "docs/new.md" in patch


def test_every_stage_has_an_english_name():
    """新增阶段必须同时给英文名：assistant 拼回复时直接按 key 取，漏了会 KeyError。"""
    from autoloop.factory.msg_en import STAGE_EN

    for stage in STAGES:
        assert STAGE_EN.get(stage), f"{stage} 没有英文名"
    assert STAGE_EN[DOC_FRESH_STAGE] == "Docs"
