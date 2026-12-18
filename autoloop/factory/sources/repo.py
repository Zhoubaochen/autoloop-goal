"""从 git remote 里认仓库地址。Gitee / GitHub 共用，不绑定任何一家。"""

from __future__ import annotations

import os
import re
import subprocess
import urllib.parse

# https://user:token@gitee.com/owner/repo.git / https://github.com/owner/repo
_HTTPS_RE = re.compile(
    r"^https?://(?:([^:/@]+)(?::([^/@]+))?@)?(?P<host>[^/]+)/(?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?/?$"
)
# git@gitee.com:owner/repo.git / ssh://git@github.com/owner/repo.git
_SSH_RE = re.compile(
    r"^(?:ssh://)?(?:[^@]+@)?(?P<host>[^:/]+)(?::[0-9]+)?[:/](?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?/?$"
)


def is_url(text: str) -> bool:
    return "://" in str(text or "") or "@" in str(text or "")


def parse_remote(url: str) -> dict | None:
    """从 remote URL 拆出 host / owner / repo / token；认不出返回 None。"""

    raw = str(url or "").strip()
    if not raw:
        return None
    for regex in (_HTTPS_RE, _SSH_RE):
        m = regex.match(raw)
        if not m:
            continue
        host = (m.group("host") or "").lower()
        owner = urllib.parse.unquote(m.group("owner") or "")
        repo = (m.group("repo") or "").removesuffix(".git")
        token = ""
        if regex is _HTTPS_RE and m.group(2):
            token = urllib.parse.unquote(m.group(2))
        if not host or not owner or not repo:
            return None
        return {"host": host, "owner": owner, "repo": repo, "token": token}
    return None


def _git(repo: str, args: list[str]) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True, text=True, timeout=20,
            encoding="utf-8", errors="replace",
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (subprocess.TimeoutExpired, OSError):
        return ""
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def remote_names(repo: str) -> list[str]:
    return [x for x in _git(repo, ["remote"]).splitlines() if x.strip()]


def remote_url(repo: str, name: str) -> str:
    return _git(repo, ["remote", "get-url", name])
