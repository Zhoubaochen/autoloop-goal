"""执行目录事实包：只给最少的状态，避免把 diff / 文件清单塞进提示词。

只放路径、git 分支与 HEAD、未提交改动数量、关键文件；文件内容不进提示词。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from .protocol import now_iso


def _git(work: str, args: list[str], timeout: int = 30):
    try:
        return subprocess.run(["git", "-C", str(work), *args],
                              capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


def workspace_facts(work: str, limit: int = 800, label: str = "执行目录") -> str:
    """采集执行目录的最小事实；work 不存在时明确返回原因，不编造。"""
    if not work or not Path(work).is_dir():
        return f"{label}不存在或未指定：{work or '(空)'}"
    lines = [f"采集时间：{now_iso()}", f"{label}：{work}"]
    git_root = _git(work, ["rev-parse", "--show-toplevel"])
    if git_root is not None and git_root.returncode == 0:
        branch = _git(work, ["rev-parse", "--abbrev-ref", "HEAD"])
        head = _git(work, ["rev-parse", "--short", "HEAD"])
        if branch is not None and branch.returncode == 0:
            lines.append(f"git 分支：{branch.stdout.strip() or '(detached)'}")
        if head is not None and head.returncode == 0:
            lines.append(f"HEAD：{head.stdout.strip()}")
        status = _git(work, ["status", "--porcelain"])
        if status is not None and status.returncode == 0:
            changed = len([x for x in status.stdout.splitlines() if x.strip()])
            lines.append(f"未提交改动：{changed} 项（不展开文件名）")
    keys = ["README.md", "AGENTS.md", "package.json", "pyproject.toml",
            "requirements.txt", "Cargo.toml", "go.mod", "Makefile",
            "pytest.ini", "tox.ini", "compose.yml", "docker-compose.yml"]
    present = [x for x in keys if (Path(work) / x).exists()]
    if present:
        lines.append("关键文件：" + "、".join(present))
    for sub in ("tests", "test", "src", "app"):
        if (Path(work) / sub).is_dir():
            lines.append(f"目录存在：{sub}/")
    text = "\n".join(lines)
    if len(text) > limit:
        text = text[:limit] + "\n…（事实包已截断）"
    return text
