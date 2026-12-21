"""工单来源的公共契约。

每个来源只干三件事：认仓库（owner/repo 从 git remote 或项目配置推）、认凭证、
拉数据（列表 / 单条）。加一个新来源只要写一个 `Source` 子类并在
`autoloop/factory/sources/__init__.py` 里 `register()` 一行。

`IssueError` 定义在这里，`autoloop/factory/issues.py` 再对外导出，保持老调用点不变。
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT = 20.0


class IssueError(RuntimeError):
    def __init__(self, code: str, message: str, status: int = 400, hint: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = int(status or 400)
        self.hint = hint


def person_name(value) -> str:
    """把 assignee 的几种写法（dict / list[dict] / 字符串）统一成人名。"""
    names: list[str] = []

    def push(item) -> None:
        if isinstance(item, dict):
            name = str(item.get("login") or item.get("name") or item.get("username")
                       or item.get("nickname") or "").strip()
        else:
            name = str(item or "").strip()
        if name and name not in names:
            names.append(name[:40])

    if isinstance(value, (list, tuple)):
        for item in value:
            push(item)
    else:
        push(value)
    return ", ".join(names[:3])


def normalise(source: str, raw: dict) -> dict:
    """远程 issue 统一成工单用得上的字段；字段名保持不变，前端不用改。"""
    raw = raw if isinstance(raw, dict) else {}
    labels = raw.get("labels") or []
    names = []
    for item in labels:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
        else:
            name = str(item or "").strip()
        if name:
            names.append(name[:24])
    user = raw.get("user")
    number = raw.get("number")
    if number is None:
        number = raw.get("iid") or raw.get("id")
    # 源头原始状态文字：GitHub 只有 open/closed，Gitee 还有 progressing/rejected，
    # 本地表格写的是中文。state 仍保留归一后的值给筛选用，state_text 给人看。
    state_text = str(raw.get("state_name") or raw.get("state") or "").strip()[:24]
    return {
        # Gitee 的编号是 IL32YO 这类字母数字串，GitHub 是整数，统一成字符串
        "number": str(number if number is not None else "").strip()[:32],
        "title": str(raw.get("title") or "").strip()[:200],
        "body": str(raw.get("body") or "").replace("\r\n", "\n").strip(),
        "state": str(raw.get("state") or "").strip().lower()[:12],
        "state_text": state_text,
        "updated_at": str(raw.get("updated_at") or raw.get("created_at") or "").strip()[:40],
        "url": str(raw.get("html_url") or raw.get("url") or "").strip()[:300],
        "labels": names[:6],
        # 表格式来源可能直接给一列人名，不一定是 Gitee 那种 {"login": ...} 对象
        "user": person_name(user)[:60],
        # 负责人：Gitee 单值 assignee，GitHub 多值 assignees，表格源直接给一列
        "assignee": person_name(raw.get("assignee") or raw.get("assignees")
                                 or raw.get("owner") or ""),
        "comments": int(raw.get("comments") or 0),
        "source": source,
    }


def http_json(url: str, headers: dict | None = None, timeout: float = TIMEOUT) -> tuple[object, dict]:
    """GET 一个 JSON 接口，返回 (解析后的对象, 响应头)。HTTP 错误原样抛给调用方判断。"""
    req = urllib.request.Request(url, headers={"User-Agent": "autoloop-factory",
                                               **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return json.loads(body) if body.strip() else None, dict(resp.headers or {})
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
        except Exception:  # noqa: BLE001 - 读不到响应体就只报状态码
            detail = ""
        err = IssueError("issue_http_error", f"{exc.code}：{detail}", 502 if exc.code >= 500 else 400)
        err.http_status = int(exc.code)
        err.detail = detail
        err.headers = dict(exc.headers or {})
        raise err from exc
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
        raise IssueError("issue_unreachable", f"连不上：{type(exc).__name__}", 502,
                         "检查网络或代理，再点一次") from exc


class Source:
    """工单来源的基类。子类至少覆盖 name / label / hosts / resolve。"""

    name = ""
    label = ""
    hosts: tuple[str, ...] = ()

    def owns_host(self, host: str) -> bool:
        host = str(host or "").lower()
        return bool(host) and any(h in host for h in self.hosts)

    def resolve(self, repo_path: str, explicit: str = "", token: str = "") -> dict:
        raise NotImplementedError

    def list_issues(self, ctx: dict, state: str = "open", page: int = 1,
                    per_page: int = 20) -> tuple[list[dict], int]:
        raise NotImplementedError

    def get_issue(self, ctx: dict, number: str) -> dict:
        raise NotImplementedError

    # ---- 给子类复用的小工具 ----
    @staticmethod
    def _ctx(provider: str, parsed: dict, token: str = "", remote: str = "") -> dict:
        return {
            "provider": provider,
            "host": str(parsed.get("host") or ""),
            "owner": str(parsed.get("owner") or ""),
            "repo": str(parsed.get("repo") or ""),
            "repo_path": f"{parsed.get('owner')}/{parsed.get('repo')}",
            "token": token or "",
            "remote": remote or "",
        }

    def _check_clean_url(self, url: str) -> str:
        import re
        return re.sub(r"(?<=://)[^/@]+@", "***@", str(url or ""))

    def _pick_remote(self, repo_path: str, explicit: str = "") -> tuple[dict, str]:
        """按「显式 > 本源 host 的 remote > 报错」定 owner/repo。"""
        from .repo import is_url, parse_remote, remote_url, remote_names

        explicit = str(explicit or "").strip()
        if explicit:
            candidate = explicit if is_url(explicit) else f"https://{explicit}"
            parsed = parse_remote(candidate)
            if not parsed or not self.owns_host(parsed.get("host") or ""):
                raise IssueError("issue_repo_invalid",
                                 f"issueRepo 认不出：「{self._check_clean_url(explicit)}」",
                                 400,
                                 f"填 {self.name} 的地址，例如 owner/repo")
            return parsed, ""

        names = remote_names(repo_path)
        # 本源名字的 remote 优先，其次按顺序找第一个本源地址
        ordered = [n for n in names if self.name in n.lower()] + [n for n in names if self.name not in n.lower()]
        for name in ordered:
            parsed = parse_remote(remote_url(repo_path, name))
            if not parsed or not self.owns_host(parsed.get("host") or ""):
                continue
            return parsed, name
        raise IssueError("issue_repo_unknown",
                         f"这个仓库没配 {self.label} remote，认不出工单来源",
                         400,
                         f"加一个 {self.label} remote，或在项目里填 issueRepo")

    @staticmethod
    def _path(base: str, owner: str, repo: str, path: str, params: dict | None = None) -> str:
        url = f"{base}/repos/{owner}/{repo}/{path}".rstrip("/")
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        return url
