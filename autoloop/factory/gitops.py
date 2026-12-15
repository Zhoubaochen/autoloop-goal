"""工厂的 git 操作：只做最小集——确认仓库、开分支、提交、拿 diff、合并。

所有调用都走 subprocess，带上超时和固定的 -c 参数，不读用户全局 git 配置里的交互项，
避免因为凭据提示或分页器把后台线程卡死。
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

GIT_CONFIG = [
    "-c", "core.pager=cat",
    "-c", "advice.detachedHead=false",
    "-c", "user.name=autoloop-factory",
    "-c", "user.email=factory@autoloop.local",
]


class GitError(RuntimeError):
    pass


def _run(repo: str, args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *GIT_CONFIG, *args],
            capture_output=True, text=True, timeout=timeout, env=env,
            encoding="utf-8", errors="replace",
        )
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git {args[0]} 超时（{timeout}s）") from exc
    except OSError as exc:
        raise GitError(f"git 不可用：{exc}") from exc


def _out(repo: str, args: list[str], timeout: int = 120) -> str:
    proc = _run(repo, args, timeout)
    if proc.returncode != 0:
        raise GitError((proc.stderr or proc.stdout or "").strip()[:500] or f"git {args[0]} 失败")
    return proc.stdout.strip()


def is_repo(repo: str) -> bool:
    path = Path(repo)
    if not path.is_dir():
        return False
    if not (path / ".git").exists():
        return False
    try:
        return bool(_out(repo, ["rev-parse", "--is-inside-work-tree"]))
    except GitError:
        return False


def current_branch(repo: str) -> str:
    return _out(repo, ["rev-parse", "--abbrev-ref", "HEAD"])


def head_sha(repo: str, ref: str = "HEAD") -> str:
    return _out(repo, ["rev-parse", ref])


def is_clean(repo: str) -> bool:
    return _out(repo, ["status", "--porcelain"]) == ""


def checkout(repo: str, ref: str) -> None:
    _out(repo, ["checkout", ref])


def create_branch(repo: str, name: str, base: str) -> None:
    _out(repo, ["checkout", "-B", name, base])


def branch_exists(repo: str, name: str) -> bool:
    try:
        _out(repo, ["rev-parse", "--verify", name])
        return True
    except GitError:
        return False


def changed_files(repo: str) -> list[str]:
    # 直接用 _run 的 stdout：_out 会 strip 整段输出，把第一行的前导空格吃掉，
    # 之后按 [3:] 切就会少一个字符（" M CHANGELOG.md" → "HANGELOG.md"）。
    proc = _run(repo, ["status", "--porcelain"])
    if proc.returncode != 0:
        raise GitError((proc.stderr or proc.stdout or "").strip()[:500] or "git status 失败")
    files = []
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        name = line[3:]
        if "->" in name:
            name = name.split("->")[-1]
        name = name.strip().strip('"')
        if name:
            files.append(name)
    return files


def add_all_commit(repo: str, message: str) -> str:
    _out(repo, ["add", "-A"])
    proc = _run(repo, ["commit", "-m", message, "--no-verify"])
    if proc.returncode != 0:
        text = (proc.stdout + proc.stderr).strip()
        raise GitError(text[:500] or "提交失败")
    return head_sha(repo)


def diff_patch(repo: str, base: str) -> str:
    return _out(repo, ["diff", f"{base}...HEAD"])


def diff_stat(repo: str, base: str) -> str:
    return _out(repo, ["diff", "--stat", f"{base}...HEAD"])


def merge_into_base(repo: str, base: str, branch: str) -> str:
    checkout(repo, base)
    proc = _run(repo, ["merge", "--no-ff", "-m", f"Merge {branch}", branch])
    if proc.returncode != 0:
        text = (proc.stdout + proc.stderr).strip()
        # 合并冲突要把工作区退回干净，避免把仓库卡在冲突状态
        _run(repo, ["merge", "--abort"])
        raise GitError(text[:500] or "合并失败")
    return head_sha(repo)


def delete_branch(repo: str, branch: str) -> None:
    if branch_exists(repo, branch):
        _run(repo, ["branch", "-D", branch])
