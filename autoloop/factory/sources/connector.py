"""把连接器当工单源：配置只写「哪个连接器 + 哪个仓库」，凭证不再重复填。

为什么要这一层：原来一个项目要选源（gitee/github/excel）、填仓库地址、再填一份令牌，
令牌和「系统参数 → 连接器」里已经配过的那份是两套东西，配错了就两边不一致。
这里改成借连接器办事：地址、令牌、鉴权方式全在连接器里配一次，项目里只留一行
「实例 id」和可选的仓库覆盖。

配置写法（项目设置的工单源那一行）：
- `repo` = `gitee`：用 gitee 这个连接器实例的默认仓库；
- `repo` = `gitee#owner/repo`：同一个连接器，但换个仓库；
- `token` 留空：令牌只存在连接器的 secret.json 里，不再进项目配置。

取数走插件的 `issues()` / `issue()`（Gitee 插件已实现）。插件没这两个函数时
明确报「这个连接器类型还不支持当工单源」，而不是拿搜索结果的近似数据冒充列表。
"""

from __future__ import annotations

from .base import IssueError, Source, normalise


def _split(spec: str) -> tuple[str, str]:
    """`gitee#owner/repo` → ("gitee", "owner/repo")；没写仓库就是空串。"""
    raw = str(spec or "").strip()
    if not raw:
        return "", ""
    cid, _, repo = raw.partition("#")
    return cid.strip(), repo.strip()


def _conn():
    """延迟导入连接器内核：factory 的模块加载顺序不该被连接器绑架。"""
    from ... import connectors as C
    return C


class ConnectorSource(Source):
    name = "connector"
    label = "连接器"
    # 不走 host 匹配：选哪个连接器是配置说了算，不从 git remote 猜
    hosts: tuple[str, ...] = ()

    def resolve(self, repo_path: str, explicit: str = "", token: str = "") -> dict:
        cid, repo = _split(explicit)
        if not cid:
            raise IssueError("issue_repo_invalid",
                             "这条工单源没写连接器",
                             400,
                             "在项目设置的工单源里填连接器实例 id，例如 gitee，"
                             "要换仓库就写 gitee#owner/repo")
        try:
            cfg = _conn().get_connector(cid)
        except _conn().ConnectorError as exc:
            raise IssueError(exc.code or "issue_source_missing", exc.message, exc.status,
                             exc.hint or "去「系统参数 → 连接器」里新建一个") from exc
        try:
            meta = _conn().TYPES.get(str(cfg.get("type") or "")) or {}
        except Exception:  # noqa: BLE001 - 类型元数据只是锦上添花，读坏了不影响取数
            meta = {}
        repo = repo or str(cfg.get("defaultRepo") or "").strip()
        if not repo:
            raise IssueError("issue_repo_invalid",
                             f"连接器「{cid}」没配默认仓库，这条源也没写仓库",
                             400,
                             f"填 {cid}#owner/repo，或给连接器补一个默认仓库")
        ctx = {
            "provider": self.name,
            "connector": cid,
            "connector_name": str(cfg.get("name") or cid),
            "type": str(cfg.get("type") or ""),
            "host": str(meta.get("host") or ""),
            "repo": repo,
            "repo_path": repo,
            # 令牌不进 ctx：取数时按 cid 调插件，内核自己去读 secret.json
            "token": "",
            "remote": "",
        }
        return ctx

    # ---- 取数 ----
    @staticmethod
    def _call(ctx: dict, name: str, *args):
        cid = str(ctx.get("connector") or "")
        try:
            return _conn().plugin_call(cid, name, *args)
        except _conn().ConnectorError as exc:
            raise IssueError(exc.code or "issue_source_failed", exc.message,
                             exc.status if exc.status in (400, 403, 404) else 502,
                             exc.hint or "") from exc

    def list_issues(self, ctx: dict, state: str = "open", page: int = 1,
                    per_page: int = 20) -> tuple[list[dict], int]:
        rows = self._call(ctx, "issues", ctx.get("repo_path") or "", state, page, per_page)
        items = [normalise(self.name, x) for x in (rows or []) if isinstance(x, dict)]
        return items, len(items)

    def get_issue(self, ctx: dict, number: str) -> dict:
        number = str(number or "").strip().lstrip("#").strip()
        if not number:
            raise IssueError("issue_number_invalid", "issue 编号不能为空", 400)
        raw = self._call(ctx, "issue", ctx.get("repo_path") or "", number)
        return normalise(self.name, dict(raw or {}))
