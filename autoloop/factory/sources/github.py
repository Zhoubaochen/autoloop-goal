"""GitHub issue 来源（REST v3）。

和 Gitee 的两处差别：
1. 令牌走 Authorization 头，不拼在 URL 上；
2. 允许匿名（不填令牌），但匿名只有 60 次/小时，超了报 issue_rate_limited。
"""

from __future__ import annotations

import os

from .base import IssueError, Source, http_json, normalise

API_BASE = "https://api.github.com"


class GitHubSource(Source):
    name = "github"
    label = "GitHub"
    hosts = ("github.com",)

    def resolve(self, repo_path: str, explicit: str = "", token: str = "") -> dict:
        parsed, remote = self._pick_remote(repo_path, explicit)
        token = (str(token or "").strip()
                 or str(parsed.get("token") or "").strip()
                 or (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip())
        parsed["repo_path"] = f"{parsed['owner']}/{parsed['repo']}"
        # 匿名允许：公共仓库没令牌也能读，限流 60 次/小时
        return self._ctx(self.name, parsed, token=token, remote=remote)

    def _request(self, ctx: dict, path: str, params: dict | None = None) -> object:
        url = self._path(API_BASE, ctx["owner"], ctx["repo"], path, params)
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if ctx.get("token"):
            headers["Authorization"] = f"Bearer {ctx['token']}"
        try:
            body, _headers = http_json(url, headers=headers)
            return body
        except IssueError as exc:
            code = getattr(exc, "http_status", 0)
            resp_headers = {str(k).lower(): v for k, v in (getattr(exc, "headers", {}) or {}).items()}
            remaining = str(resp_headers.get("x-ratelimit-remaining") or "").strip()
            if code in (401, 403) and remaining == "0":
                raise IssueError("issue_rate_limited",
                                 "GitHub 匿名访问次数用完了（60 次/小时）", 429,
                                 "在项目里填 issueToken，换一个有额度的令牌") from exc
            if code in (401, 403):
                raise IssueError("issue_token_invalid",
                                 "GitHub 拒绝了这次请求（令牌无权限或已失效）", 403,
                                 "检查 issueToken 是否有 repo 读权限") from exc
            if code == 404:
                raise IssueError("issue_not_found", "GitHub 上没有这个 issue 或没有访问权限",
                                 404) from exc
            if code:
                raise IssueError("issue_http_error", f"GitHub 返回 {code}：{exc.detail}", 502) from exc
            if exc.code == "issue_unreachable":
                raise IssueError("issue_unreachable", f"连不上 GitHub：{exc.message}", 502) from exc
            raise

    def list_issues(self, ctx: dict, state: str = "open", page: int = 1,
                    per_page: int = 20) -> tuple[list[dict], int]:
        state = state if state in {"open", "closed", "all"} else "open"
        page = max(1, int(page or 1))
        per_page = min(100, max(1, int(per_page or 20)))
        rows = self._request(ctx, "issues", {"state": state, "page": page,
                                            "per_page": per_page,
                                            "sort": "updated", "direction": "desc"})
        if not isinstance(rows, list):
            raise IssueError("issue_bad_json", "GitHub 返回的 issue 列表格式不对", 502)
        # GitHub 的 issue 列表里混着 PR，带 pull_request 的都要剔掉
        items = [normalise(self.name, x) for x in rows
                 if isinstance(x, dict) and not x.get("pull_request")]
        return items, len(items)

    def get_issue(self, ctx: dict, number: str) -> dict:
        number = str(number or "").strip().lstrip("#").strip()
        if not number:
            raise IssueError("issue_number_invalid", "issue 编号不能为空", 400)
        raw = self._request(ctx, f"issues/{number}")
        if not isinstance(raw, dict):
            raise IssueError("issue_bad_json", "GitHub 返回的 issue 格式不对", 502)
        if raw.get("pull_request"):
            raise IssueError("issue_not_issue", "这个编号是 PR，不是 issue",
                             400, "填 issue 编号，不要填 PR 编号")
        return normalise(self.name, raw)
