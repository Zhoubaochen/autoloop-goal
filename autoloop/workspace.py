"""执行目录事实包：给 Agent 一份可核对的文件/仓库状态，避免凭记忆下结论。

只放状态、差异摘要、关键清单和最近改动，不塞文件正文；总量截断。
文件里的文字仍按不可信数据处理。
"""

from __future__ import annotations

import os
import subprocess
from datetime import datetime
from pathlib import Path

from .protocol import now_iso


def _git(work: str, args: list[str], timeout: int = 30):
    try:
        return subprocess.run(["git", "-C", str(work), *args],
                              capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


def workspace_facts(work: str, limit: int = 3200, label: str = "执行目录") -> str:
    """采集执行目录事实；work 不存在时明确返回原因，不编造。"""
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
        status = _git(work, ["status", "--short", "--untracked-files=all"])
        if status is not None and status.returncode == 0:
            rows = [x for x in status.stdout.splitlines() if x.strip()]
            lines.append("git status：")
            lines.append("\n".join(f"  {x[:180]}" for x in rows[:35])
                         or f"  ({label}干净)")
            if len(rows) > 35:
                lines.append(f"  …另有 {len(rows) - 35} 条未列出")
        stat = _git(work, ["diff", "--stat", "--no-color"])
        if stat is not None and stat.returncode == 0 and stat.stdout.strip():
            rows = stat.stdout.strip().splitlines()
            lines.append("未提交差异（diff --stat）：")
            lines.append("\n".join(f"  {x[:180]}" for x in rows[-25:]))
    try:
        names = sorted(os.listdir(work))
    except OSError:
        names = []
    if names:
        lines.append("顶层条目（最多 40 个）：")
        lines.append("\n".join(
            "  " + (x[:80] + "/" if (Path(work) / x).is_dir() else x[:80])
            for x in names[:40]))
    keys = ["README.md", "AGENTS.md", "package.json", "pyproject.toml",
            "requirements.txt", "Cargo.toml", "go.mod", "Makefile",
            "pytest.ini", "tox.ini", "compose.yml", "docker-compose.yml"]
    present = [x for x in keys if (Path(work) / x).exists()]
    if present:
        lines.append("关键文件：" + "、".join(present))
    for sub in ("tests", "test", "src", "app"):
        if (Path(work) / sub).is_dir():
            lines.append(f"目录存在：{sub}/")
    recent = []
    count = 0
    skip = {".git", "node_modules", "__pycache__", ".venv", "venv", ".next", "dist"}
    try:
        for root, dirs, files in os.walk(work):
            dirs[:] = [d for d in dirs if d not in skip]
            for name in files:
                if name.endswith((".pyc", ".log", ".tmp")):
                    continue
                p = Path(root) / name
                try:
                    st = p.stat()
                except OSError:
                    continue
                recent.append((st.st_mtime, str(p.relative_to(work))))
                count += 1
                if count >= 300:
                    break
            if count >= 300:
                break
    except OSError:
        pass
    if recent:
        recent.sort(reverse=True)
        lines.append("最近改动（前 15 个）：")
        lines.append("\n".join(
            f"  {rel}  {datetime.fromtimestamp(mt).strftime('%m-%d %H:%M')}"
            for mt, rel in recent[:15]))
    text = "\n".join(lines)
    if len(text) > limit:
        text = text[:limit] + "\n…（事实包已截断）"
    return text
