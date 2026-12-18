"""工单来源的兼容入口。

真正的实现搬到了 `autoloop/factory/sources/`：每个来源一个文件，注册在
`sources.__init__` 的注册表里。这里保留老的函数名，老调用点不用改。

凭证优先级：项目配置给的 token > remote URL 里嵌的令牌 > 环境变量。
任何一个 token 都不会写进 project.json / 工单，也不会出现在异常信息里。
"""

from __future__ import annotations

import re

from . import sources as _sources
from .sources import IssueError, normalise  # noqa: F401 - 对外仍然从这里导入
from .sources.repo import parse_remote, remote_names, remote_url  # noqa: F401 - 老调用点在用


def _clean_url(url: str) -> str:
    # 别把令牌带进任何日志或报错
    return re.sub(r"(?<=://)[^/@]+@", "***@", str(url or ""))


def _provider_of(ctx: dict):
    return _sources.get(str((ctx or {}).get("provider") or "gitee"))


def resolve(repo: str, explicit: str = "", source: str = "gitee", token: str = "") -> dict:
    """确定工单来源。explicit 可以写 gitee.com/owner/repo，也可以只写 owner/repo。"""
    return _sources.get(source or "gitee").resolve(repo, explicit, token)


def list_issues(ctx: dict, state: str = "open", page: int = 1,
                per_page: int = 20) -> tuple[list[dict], int]:
    return _provider_of(ctx).list_issues(ctx, state=state, page=page, per_page=per_page)


def get_issue(ctx: dict, number: str) -> dict:
    return _provider_of(ctx).get_issue(ctx, number)


def available() -> list[dict]:
    return _sources.available()
