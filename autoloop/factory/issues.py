"""把 Gitee issue 拉成工单来源。

只做三件事：认仓库（owner/repo 从 git remote 推）、认凭证（token 不落盘）、拉数据。

凭证优先级：项目配置显式给的 token > remote URL 里嵌的令牌 > 环境变量 GITEE_TOKEN。
任何一个 token 都不会写进 project.json / 工单，也不会出现在异常信息里。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request

API_BASE = "https://gitee.com/api/v5"
TIMEOUT = 20.0

# https://user:token@gitee.com/owner/repo.git / https://gitee.com/owner/repo
_HTTPS_RE = re.compile(
    r"^https?://(?:([^:/@]+)(?::([^/@]+))?@)?(?P<host>[^/]+)/(?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?/?$"
)
# git@gitee.com:owner/repo.git
_SSH_RE = re.compile(r"^(?:ssh://)?(?:[^@]+@)?(?P<host>[^:/]+)(?::[0-9]+)?[:/](?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?/?$")


class IssueError(RuntimeError):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = int(status or 400)


def _clean_url(url: str) -> str:
    # 别把令牌带进任何日志或报错
    return re.sub(r"(?<=://)[^/@]+@", "***@", str(url or ""))


def parse_remote(url: str) -> dict | None:
    """从 remote URL 拆出 host / owner / repo / token；不是 gitee 的返回 None。"""
    raw = str(url or "").strip()
    if not raw:
        return None
    for regex in (_HTTPS_RE, _SSH_RE):
        m = regex.match(raw)
        if not m:
            continue
        host = (m.group("host") or "").lower()
        if host not in {"gitee.com", "gitee.com.cn"}:
            return None
        owner = urllib.parse.unquote(m.group("owner") or "")
        repo = (m.group("repo") or "").removesuffix(".git")
        token = ""
        if regex is _HTTPS_RE and m.group(2):
            token = urllib.parse.unquote(m.group(2))
        if not owner or not repo:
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


def resolve(repo: str, explicit: str = "") -> dict:
    """确定 issue 源。explicit 可以写 gitee.com/owner/repo，也可以只写 owner/repo。"""
    explicit = str(explicit or "").strip()
    if explicit:
        parsed = parse_remote(explicit if "://" in explicit or "@" in explicit else f"https://{explicit}")
        if not parsed:
            raise IssueError("issue_repo_invalid", f"issueRepo 认不出：「{explicit}」",
                             400)
        parsed["repo_path"] = f"{parsed['owner']}/{parsed['repo']}"
        return _with_token(parsed, where=f"issueRepo={explicit}")

    names = remote_names(repo)
    # gitee 名字的 remote 优先，其次按顺序找第一个 gitee 地址
    ordered = [n for n in names if "gitee" in n.lower()] + [n for n in names if "gitee" not in n.lower()]
    for name in ordered:
        parsed = parse_remote(remote_url(repo, name))
        if parsed:
            parsed["repo_path"] = f"{parsed['owner']}/{parsed['repo']}"
            parsed["remote"] = name
            return _with_token(parsed, where=f"remote {name}")
    raise IssueError("issue_repo_unknown", "这个仓库没配 gitee remote，认不出 issue 源",
                     400)


def _with_token(parsed: dict, where: str) -> dict:
    if not parsed.get("token"):
        env = (os.environ.get("GITEE_TOKEN") or os.environ.get("GITEE_ACCESS_TOKEN") or "").strip()
        if env:
            parsed["token"] = env
    if not parsed.get("token"):
        raise IssueError(
            "issue_token_missing",
            f"「{parsed['repo_path']}」没有可用令牌（{where}）",
            400,
        )
    return parsed


def _request(ctx: dict, path: str, params: dict | None = None) -> object:
    query = dict(params or {})
    query["access_token"] = ctx["token"]
    url = f"{API_BASE}/repos/{ctx['repo_path']}/{path}?{urllib.parse.urlencode(query)}"
    req = urllib.request.Request(url, headers={"User-Agent": "autoloop-factory", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:  # noqa: BLE001
            detail = ""
        if exc.code in (401, 403):
            raise IssueError("issue_token_invalid", "Gitee 拒绝了这次请求（令牌无权限或已失效）", 403) from exc
        if exc.code == 404:
            raise IssueError("issue_not_found", "Gitee 上没有这个 issue 或没有访问权限", 404) from exc
        raise IssueError("issue_http_error", f"Gitee 返回 {exc.code}：{detail}", 502) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise IssueError("issue_unreachable", f"连不上 Gitee：{type(exc).__name__}", 502) from exc
    try:
        return json.loads(body)
    except ValueError as exc:
        raise IssueError("issue_bad_json", "Gitee 返回的不是 JSON", 502) from exc


def normalise(raw: dict) -> dict:
    labels = raw.get("labels") or []
    names = []
    for item in labels:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
        else:
            name = str(item or "").strip()
        if name:
            names.append(name[:24])
    user = raw.get("user") if isinstance(raw.get("user"), dict) else {}
    return {
        "number": int(raw.get("number") or 0),
        "title": str(raw.get("title") or "").strip()[:200],
        "body": str(raw.get("body") or "").replace("\r\n", "\n").strip(),
        "state": str(raw.get("state") or "").strip().lower()[:12],
        "updated_at": str(raw.get("updated_at") or raw.get("created_at") or "").strip()[:40],
        "url": str(raw.get("html_url") or "").strip()[:300],
        "labels": names[:6],
        "user": str(user.get("login") or user.get("name") or "").strip()[:60],
        "comments": int(raw.get("comments") or 0),
    }


def list_issues(ctx: dict, state: str = "open", page: int = 1, per_page: int = 20) -> tuple[list[dict], int]:
    state = state if state in {"open", "closed", "all"} else "open"
    page = max(1, int(page or 1))
    per_page = min(50, max(1, int(per_page or 20)))
    rows = _request(ctx, "issues", {"state": state, "page": page, "per_page": per_page,
                                    "sort": "updated", "direction": "desc"})
    if not isinstance(rows, list):
        raise IssueError("issue_bad_json", "Gitee 返回的 issue 列表格式不对", 502)
    items = [normalise(x) for x in rows if isinstance(x, dict)]
    # issue 编号倒序（最新在前）比 updated_at 更稳定好读
    items.sort(key=lambda x: x["number"], reverse=True)
    return items, len(items)


def get_issue(ctx: dict, number: int) -> dict:
    try:
        number = int(number)
    except (TypeError, ValueError):
        raise IssueError("issue_number_invalid", "issue 编号必须是数字", 400) from None
    if number <= 0:
        raise IssueError("issue_number_invalid", "issue 编号必须是正整数", 400)
    raw = _request(ctx, f"issues/{number}")
    if not isinstance(raw, dict):
        raise IssueError("issue_not_found", f"Gitee 上没有 #{number}", 404)
    return normalise(raw)
