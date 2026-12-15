"""porcelain 解析不许吃字符：第一行是「已跟踪文件被改」时曾丢首字母。"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from autoloop.factory import gitops


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   capture_output=True, text=True)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    (path / "CHANGELOG.md").write_text("a\n", encoding="utf-8")
    (path / "README.md").write_text("r\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return path


def test_modified_first_line_keeps_full_name(repo: Path) -> None:
    """第一行是 " M CHANGELOG.md"：整体 strip 会让名字掉一个字符。"""
    (repo / "CHANGELOG.md").write_text("a\nb\n", encoding="utf-8")
    assert gitops.changed_files(str(repo)) == ["CHANGELOG.md"]


def test_untracked_and_modified_together(repo: Path) -> None:
    (repo / "CHANGELOG.md").write_text("a\nb\n", encoding="utf-8")
    (repo / "NEW.md").write_text("n\n", encoding="utf-8")
    names = gitops.changed_files(str(repo))
    assert names == ["CHANGELOG.md", "NEW.md"]
