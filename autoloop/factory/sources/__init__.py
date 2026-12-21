"""工单来源注册表。

加一个新来源（企业内部迭代平台、测试平台……）只要：
1. 写一个 `Source` 子类，实现 resolve / list_issues / get_issue；
2. 在这里 import 并 `register("名字", 实例)` 一行。

剩下的（项目配置下拉、拉取弹窗、导入、同步）都是通用的，不用改。
"""

from __future__ import annotations

from .base import IssueError, Source, normalise  # noqa: F401 - 对外复用

_REGISTRY: dict[str, Source] = {}


def register(name: str, provider: Source | None = None):
    """登记一个来源；也可以当装饰器用。"""
    if provider is None:
        def _wrap(cls):
            register(name, cls())
            return cls
        return _wrap
    _REGISTRY[str(name)] = provider
    return provider


def get(name: str = "") -> Source:
    key = str(name or "").strip().lower() or "gitee"
    provider = _REGISTRY.get(key)
    if provider is None:
        names = "、".join(k for k in _REGISTRY)
        raise IssueError("issue_source_unknown", f"没有这个工单源：{key}（可用：{names}）",
                         400, "在项目设置里从下拉里选一个源")
    return provider


def available() -> list[dict]:
    return [{"name": k, "label": v.label or k} for k, v in _REGISTRY.items()]


def names() -> list[str]:
    return list(_REGISTRY)


from .gitee import GiteeSource  # noqa: E402 - 先定义注册表再注册，避免循环导入
from .github import GitHubSource  # noqa: E402
from .excel import ExcelSource  # noqa: E402
from .connector import ConnectorSource  # noqa: E402

register("gitee", GiteeSource())
register("github", GitHubSource())
register("excel", ExcelSource())
# 借连接器取 issue：地址和令牌只在连接器里配一次，项目里只写「实例 id[#仓库]」
register("connector", ConnectorSource())
