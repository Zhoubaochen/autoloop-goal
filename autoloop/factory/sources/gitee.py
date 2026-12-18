"""Gitee issue 来源。

凭证优先级：项目配置给的 token > remote URL 里嵌的令牌 > 环境变量 GITEE_TOKEN。
任何一个 token 都不会写进 project.json / 工单，也不会出现在异常信息里。
"""

from __future__ import annotations

import os
import urllib.parse

from .base import IssueError, Source, http_json, normalise

API_BASE = "https://gitee.com/api/v5"


class GiteeSource(Source):
    name = "gitee"
    label = "Gitee"
    hosts = ("gitee.com",)

    def resolve(self, repo_path: str, explicit: str = "", token: str = "") -> dict:
        parsed, remote = self._pick_remote(repo_path, explicit)
        token = (str(token or "").strip()
                 or str(parsed.get("token") or "").strip()
                 or (os.environ.get("GITEE_TOKEN") or os.environ.get("GITEE_ACCESS_TOKEN") or "").strip())
        parsed["repo_path"] = f"{parsed['owner']}/{parsed['repo']}"
        if not token:
            where = f"remote {remote}" if remote else f"issueRepo={explicit}"
            raise IssueError(
                "issue_token_missing",
                f"「{parsed['repo_path']}」没有可用令牌（{where}）",
                400,
                "在项目里填 issueToken，或给 remote 地址带上令牌",
            )
        return self._ctx(self.name, parsed, token=token, remote=remote)

    def _request(self, ctx: dict, path: str, params: dict | None = None) -> object:
        query = dict(params or {})
        query["access_token"] = ctx["token"]
        url = (f"{API_BASE}/repos/{ctx['repo_path']}/{path}?"
               f"{urllib.parse.urlencode(query)}")
        try:
            body, _headers = http_json(url)
            return body
        except IssueError as exc:
            code = getattr(exc, "http_status", 0)
            detail = str(getattr(exc, "detail", "") or "")[:200]
            if code in (401, 403):
                raise IssueError("issue_token_invalid",
                                 "Gitee 拒绝了这次请求（令牌无权限或已失效）", 403,
                                 "换一个有效的 access_token") from exc
            if code == 404:
                raise IssueError("issue_not_found", "Gitee 上没有这个 issue 或没有访问权限",
                                 404) from exc
            if code:
                raise IssueError("issue_http_error", f"Gitee 返回 {code}：{detail}", 502) from exc
            if exc.code == "issue_unreachable":
                raise IssueError("issue_unreachable", f"连不上 Gitee：{exc.message}", 502) from exc
            raise

    def list_issues(self, ctx: dict, state: str = "open", page: int = 1,
                    per_page: int = 20) -> tuple[list[dict], int]:
        state = state if state in {"open", "closed", "all"} else "open"
        page = max(1, int(page or 1))
        per_page = min(50, max(1, int(per_page or 20)))
        rows = self._request(ctx, "issues", {"state": state, "page": page,
                                            "per_page": per_page,
                                            "sort": "updated", "direction": "desc"})
        if not isinstance(rows, list):
            raise IssueError("issue_bad_json", "Gitee 返回的 issue 列表格式不对", 502)
        items = [normalise(self.name, x) for x in rows if isinstance(x, dict)]
        # 编号是字母数字串，按数值排会抛 TypeError；Gitee 已按更新倒序返回，保持原序即可
        return items, len(items)

    def get_issue(self, ctx: dict, number: str) -> dict:
        number = str(number or "").strip().lstrip("#").strip()
        if not number:
            raise IssueError("issue_number_invalid", "issue 编号不能为空", 400)
        raw = self._request(ctx, f"issues/{urllib.parse.quote(number)}")
        if not isinstance(raw, dict):
            raise IssueError("issue_bad_json", "Gitee 返回的 issue 格式不对", 502)
        return normalise(self.name, raw)
