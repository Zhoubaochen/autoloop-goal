"""工厂的 git 操作：只做最小集——确认仓库、开分支、提交、拿 diff、合并。

所有调用都走 subprocess，带上超时和固定的 -c 参数，不读用户全局 git 配置里的交互项，
避免因为凭据提示或分页器把后台线程卡死。
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path

GIT_CONFIG = [
    "-c", "core.pager=cat",
    "-c", "advice.detachedHead=false",
    "-c", "user.name=autoloop-factory",
    "-c", "user.email=factory@autoloop.local",
]


class GitError(RuntimeError):
    pass


_REPO_LOCKS: dict[str, threading.Lock] = {}
_REPO_LOCKS_GUARD = threading.Lock()


def _repo_lock(repo: str) -> threading.Lock:
    """同一个仓库的 git 命令串行跑：一轮收尾 checkout 和下一轮开工可能同时动它。"""
    key = os.path.normcase(os.path.abspath(str(repo)))
    with _REPO_LOCKS_GUARD:
        lock = _REPO_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _REPO_LOCKS[key] = lock
        return lock


def _lock_file_busy(proc: subprocess.CompletedProcess) -> bool:
    text = f"{proc.stderr or ''}{proc.stdout or ''}"
    return "index.lock" in text and "File exists" in text


def _run(repo: str, args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    with _repo_lock(repo):
        for attempt in range(3):
            try:
                proc = subprocess.run(
                    ["git", "-C", str(repo), *GIT_CONFIG, *args],
                    capture_output=True, text=True, timeout=timeout, env=env,
                    encoding="utf-8", errors="replace",
                )
            except subprocess.TimeoutExpired as exc:
                raise GitError(f"git {args[0]} 超时（{timeout}s）") from exc
            except OSError as exc:
                raise GitError(f"git 不可用：{exc}") from exc
            # 别的进程（或上一次没收干净）留下的 index.lock：等一下再试，别直接把整轮打成 blocked
            if proc.returncode != 0 and _lock_file_busy(proc) and attempt < 2:
                time.sleep(0.4 * (attempt + 1))
                continue
            return proc
    return proc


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


def commit_exists(repo: str, sha: str) -> bool:
    """这个 commit 还在仓库里吗；空 sha 一律当不存在。"""
    if not sha:
        return False
    proc = _run(repo, ["cat-file", "-e", f"{sha}^{{commit}}"])
    return proc.returncode == 0


def is_ancestor(repo: str, older: str, newer: str) -> bool:
    """older 是不是 newer 的祖先提交。"""
    if not older or not newer:
        return False
    return _run(repo, ["merge-base", "--is-ancestor", older, newer]).returncode == 0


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


def collect_changes(repo: str, base: str) -> tuple[str, str]:
    """提交后拿「累计补丁 / 统计」：一次 git diff 就够。

    以前这里还要单独跑 `git diff --stat`，大仓库上多一次全工作区扫描就是几秒；
    统计改成在补丁上数行。
    """
    proc = _run(repo, ["diff", f"{base}...HEAD"])
    if proc.returncode != 0:
        raise GitError((proc.stderr or proc.stdout or "").strip()[:500] or "git diff 失败")
    patch = proc.stdout
    added = removed = 0
    touched: list[str] = []
    for line in patch.splitlines():
        if line.startswith("+++ b/"):
            touched.append(line[6:])
        elif line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    stat = f" {len(touched)} file(s) changed, {added} insertion(+), {removed} deletion(-)"
    return patch, stat


def diff_worktree(repo: str, base: str) -> str:
    """工作区相对 base 的全部改动，含新建文件（先 stage 再 diff --cached，不动 HEAD）。

    文档保鲜段要在提交前就看清 Agent 到底碰了哪些文件，`git diff base` 看不到
    未跟踪的新文件，所以先把工作区 stage 一遍再比。
    """
    _out(repo, ["add", "-A"])
    return _out(repo, ["diff", "--cached", base])


def make_shared_copy(main_repo: str, dest: str, base: str) -> str:
    """给工厂建专用工作副本：对象库共享主仓库，不复制历史。

    大仓库的大头通常是 .git 历史，--shared 只写工作区文件、不搬 objects，
    建一次几秒；之后所有工单都在副本里切分支，不再打扰用户正在用的仓库。
    """
    if Path(dest).exists():
        if is_repo(dest):
            return dest
        raise GitError(f"{dest} 已存在但不是 git 仓库，先把它删掉或改名")
    parent = str(Path(dest).parent)
    os.makedirs(parent, exist_ok=True)
    proc = _run(parent, ["clone", "--shared", "-q", "--branch", base, main_repo, dest],
                timeout=900)
    if proc.returncode != 0:
        raise GitError((proc.stderr or proc.stdout or "").strip()[:500] or "建工作副本失败")
    allow_update_instead(main_repo)
    return dest


def sync_work_copy(work: str, base: str) -> None:
    """开工前把副本的基线推进到主仓库最新；有本地改动就跳过，不覆盖任何东西。"""
    if not is_clean(work):
        return
    if _run(work, ["fetch", "-q", "--prune", "origin"], timeout=300).returncode != 0:
        return
    if not branch_exists(work, base):
        _run(work, ["fetch", "-q", "origin", f"{base}:{base}"], timeout=300)
        return
    if current_branch(work) == base:
        _run(work, ["merge", "-q", "--ff-only", f"origin/{base}"])
    else:
        # 不在基线分支上就只平移引用，不动当前工作区
        proc = _run(work, ["rev-parse", f"origin/{base}"])
        if proc.returncode == 0:
            _run(work, ["update-ref", f"refs/heads/{base}", proc.stdout.strip()])


def push_back(work: str, base: str) -> None:
    proc = _run(work, ["push", "-q", "origin", f"{base}:{base}"], timeout=300)
    if proc.returncode != 0:
        raise GitError((proc.stderr or proc.stdout or "").strip()[:500]
                       or f"把 {base} 推回主仓库失败")


def allow_update_instead(repo: str) -> None:
    """主仓库正停在基线上时，推送会被 denyCurrentBranch 挡掉。

    改成 updateInstead 后允许推送并顺手同步工作区；主仓库有未提交改动时 git 仍会
    拒绝，所以不会覆盖正在写的东西。
    """
    _run(repo, ["config", "receive.denyCurrentBranch", "updateInstead"])


# ---------------- 基线同步 ----------------

def fetch(repo: str) -> None:
    """从 origin（工厂副本里就是主仓库路径）取最新引用。"""
    proc = _run(repo, ["fetch", "-q", "--prune", "origin"], timeout=300)
    if proc.returncode != 0:
        raise GitError((proc.stderr or proc.stdout or "").strip()[:300] or "git fetch 失败")


def behind_count(repo: str, old: str, new: str) -> int:
    """old 到 new 之间有多少提交；算不出来就当 0，别让页面因为这个 500。"""
    try:
        out = _out(repo, ["rev-list", "--count", f"{old}..{new}"])
    except GitError:
        return 0
    return int(out) if out.isdigit() else 0


def is_ancestor(repo: str, older: str, newer: str) -> bool:
    return _run(repo, ["merge-base", "--is-ancestor", older, newer]).returncode == 0


def merge_ref(repo: str, ref: str) -> bool:
    """把 ref 并进当前分支；冲突就 abort 退回干净状态，返回 False。"""
    proc = _run(repo, ["merge", "--no-ff", "--quiet", "-m", f"Merge {ref}", ref])
    if proc.returncode == 0:
        return True
    _run(repo, ["merge", "--abort"])
    return False
