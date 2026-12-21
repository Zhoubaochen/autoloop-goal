# 接一个新的工单数据源

工单来源是一个注册表，每个来源只回答三个问题：**这是哪个仓库 / 有哪些 issue / 这一条 issue 长什么样**。
拉取弹窗、导入工单、同步标题与正文、项目设置里的下拉，全都由通用代码处理，新源不用碰它们。

## 零、先别写代码：现成源够不够

内置四个源，能覆盖就不要新写：

| 源 | 什么时候用 | 项目里怎么配 |
|---|---|---|
| `connector` | **首选**：仓库地址和令牌已经在「系统参数 → 连接器」里配过 | 工单源选「连接器」，地址填连接器实例 id（如 `gitee`），要换仓库写 `gitee#owner/repo`；令牌留空 |
| `gitee` | 还没建连接器，只在项目里临时拉 Gitee issue | 工单地址留空走 remote，或填 `owner/repo`；令牌必填 |
| `github` | 同上，GitHub | 同上；令牌可空（匿名 60 次/小时） |
| `excel` | 本地 `.xlsx` / `.csv` 台账 | 工单源选「本地 Excel / CSV」，工单地址填文件绝对路径 |

`connector` 只借用连接器的地址和令牌，渠道是插件的 `issues()` / `issue()`：所以**换一个接口系统
（GitLab、CNB、Jira 插件）只要补这两个函数，工单源不用再写一套**。插件没实现时明确报
`connector_unsupported`，不会拿搜索结果冒充列表。项目配置里因此不再需要令牌：

```json
"issueSources": [{"source": "connector", "repo": "gitee"}]
```

用户说「把 D:\data\tickets.xlsx 接成工单源」这种，**一句话就够**：

- 会话入口直接说这句话，助手会走 `source_add` 动作，改好项目配置并试拉一次，
  回复里列出能拉到的条数；
- 或者手动在项目设置里加一条源：工单源选「本地 Excel / CSV」，地址填文件绝对路径，保存后点「拉取工单」勾选导入。

**一个项目可以配多个源**（见第六节）：项目字段是 `issueSources: [{source, repo, token, label}]`，
一个 Gitee 仓库加一张本地表、或者两张不同的表，都行。老的单源字段
`issueSource/issueRepo/issueToken` 继续可读，读时自动当成唯一一条。

excel 源认的列（大小写、中英文都行）：`number/编号`、`title/标题`、`body/描述/正文`、
`state/状态`（关闭、完成、已完成 都归一成 closed，空 = open）、`updated_at/更新时间`、
`url/链接`、`labels/标签`、`user/负责人`。编号空着用行号。xlsx 需要 `openpyxl`，
没装会报 `issue_dependency_missing` 并提示 `pip install openpyxl`。

现成源都不满足（企业迭代平台、测试平台、Jira……）再往下写。

## 一、什么时候需要新源

- 已有的源不够：现在内置 `gitee`、`github`、`excel`。
- 企业内部迭代平台的故事、测试平台的问题单、Jira、禅道……
- 用户的原话通常是：「把 xx 接成工单源」「能不能直接从 xx 拉工单」。

## 二、契约

文件位置：`autoloop/factory/sources/<名字>.py`。

```python
from .base import Source, IssueError, normalise

class XxxSource(Source):
    name = "xxx"          # 项目配置 issueSource 里填这个
    label = "XX 平台"      # 下拉里显示的名字
    hosts = ("xxx.com",)  # 网络型源填域名；文件型源留空 ()

    def resolve(self, repo_path: str, explicit: str = "", token: str = "") -> dict:
        """认仓库 / 认文件，返回 ctx。认不出就抛 IssueError。"""

    def list_issues(self, ctx, state="open", page=1, per_page=20) -> tuple[list[dict], int]:
        """返回 (规范化后的 issue 列表, 本页条数)。"""

    def get_issue(self, ctx, number: str) -> dict:
        """返回单条 issue。"""
```

### ctx 字段（通用代码只认这些）

| 字段 | 含义 |
|---|---|
| `provider` | 源名字，写进工单 `source.provider` |
| `host` / `owner` / `repo` | 仓库坐标；文件型源可以填占位（`local` / 文件名） |
| `repo_path` | `owner/repo`，给页面显示用；文件型源填文件路径 |
| `token` | 凭证，可以空 |
| `remote` | 命中的 git remote 名，没有就空 |

推荐直接用 `self._ctx(self.name, parsed, token=..., remote=...)` 生成。

### issue 字段（用 `normalise` 转换，别自己拼）

`number`（字符串）、`title`、`body`、`state`、`updated_at`、`url`、`labels`、`user`、`comments`。
`normalise(self.name, raw)` 会补一个 `source` 字段，其余原样保留。

### 错误码（前端会按码给提示，别自造）

| code | 什么时候 |
|---|---|
| `issue_source_unknown` | 项目里填了没注册的源（注册表自动抛，不用你写） |
| `issue_repo_invalid` | issueRepo 填得不对 |
| `issue_repo_unknown` | 从仓库 remote 认不出来 |
| `issue_token_missing` | 必须有凭证但没有 |
| `issue_token_invalid` | 凭证被拒 |
| `issue_not_found` | 这条 issue 不存在或没权限 |
| `issue_rate_limited` | 被限流（要给出「填 token」这种可执行提示） |
| `issue_http_error` | 其它 HTTP 错 |
| `issue_unreachable` | 连不上 |
| `issue_bad_json` | 返回的不是预期结构 |

## 三、接入五步

1. **写类**：新建 `autoloop/factory/sources/<名字>.py`，按上面的契约实现三个方法。
   网络型源把 HTTP 请求包一层 try，HTTP 错误映射到上面的错误码（参考 `gitee.py` / `github.py`）。
2. **注册**：在 `autoloop/factory/sources/__init__.py` 末尾加一行
   `register("<名字>", XxxSource())`。项目设置的下拉会立刻出现它。
3. **项目配置**：在项目的工单源列表里加一条 `{source: "<名字>", repo: <地址>, token: <凭证>, label: <备注名>}`。
   同一源可以加多条（两张表、两个仓库都行）。老的单源字段仍兼容，但新代码一律走列表。
4. **补测试**：新建 `tests/test_factory_sources_<名字>.py`，不要打真网络。
   把模块里的 HTTP 函数换成假函数（`monkeypatch.setattr(module, "http_json", fake)`），
   至少覆盖：列、取、认证失败、找不到、数据格式异常。
5. **实测**：起服务后到页面点「拉取工单」→ 能列出；勾一条导入 → 工单的 `source.provider`
   是新源；点「同步」→ 远程改了标题/正文能刷回来。

## 四、文件型源（本地 Excel / CSV）怎么接

**excel 已经内置**（`autoloop/factory/sources/excel.py`），本节讲的是「再写一个别的文件型源」
（比如多维表导出、内部台账系统导出的固定格式）。骨架直接抄 `excel.py` 和
`tests/test_factory_sources_excel.py`，别从零写。

三个要点：

- `resolve()` 把 `explicit`（项目里的 `issueRepo`）当**文件路径**用，校验存在、扩展名、必填列；
  返回 `ctx = {"provider": "excel", "repo_path": 路径, "path": 路径, "token": ""}`。
- `list_issues()` 读文件，每一行是一条 issue；`number` 取表格里的编号列，没编号就用行号。
- `get_issue()` 重新读文件按编号找；找不到抛 `issue_not_found`。

CSV 用标准库 `csv` 就够；`.xlsx` 需要 `openpyxl`，没装就抛
`IssueError("issue_dependency_missing", "读 xlsx 需要 openpyxl", 400, "pip install openpyxl 或另存为 csv")`。

表格至少要有这些列（大小写不敏感，中文列名做映射也可以）：
`number`（可空）、`title`、`body`、`state`（可空，默认 open）、`updated_at`（可空）。

骨架：

```python
from __future__ import annotations

import csv
from pathlib import Path

from .base import IssueError, Source, normalise


class ExcelSource(Source):
    name = "excel"
    label = "本地 Excel / CSV"
    hosts = ()

    def resolve(self, repo_path: str, explicit: str = "", token: str = "") -> dict:
        path = Path(str(explicit or "").strip()).expanduser()
        if not str(path):
            raise IssueError("issue_repo_invalid", "没填表格路径", 400,
                             "在项目设置的 issueRepo 里填 xlsx/csv 的绝对路径")
        if not path.is_file():
            raise IssueError("issue_repo_invalid", f"文件不存在：{path}", 400)
        if path.suffix.lower() not in {".csv", ".xlsx"}:
            raise IssueError("issue_repo_invalid", f"只支持 csv / xlsx：{path.suffix}", 400)
        return {"provider": self.name, "host": "local", "owner": "local",
                "repo": path.name, "repo_path": str(path), "token": "", "remote": "",
                "path": str(path)}

    def _rows(self, ctx) -> list[dict]:
        path = Path(ctx["path"])
        if path.suffix.lower() == ".csv":
            with path.open(newline="", encoding="utf-8-sig") as fh:
                return [dict(r) for r in csv.DictReader(fh)]
        try:
            from openpyxl import load_workbook
        except ImportError as exc:
            raise IssueError("issue_dependency_missing", "读 xlsx 需要 openpyxl", 400,
                             "pip install openpyxl，或把表格另存为 csv") from exc
        wb = load_workbook(path, read_only=True, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return []
        head = [str(c or "").strip().lower() for c in rows[0]]
        return [dict(zip(head, r)) for r in rows[1:]]

    def list_issues(self, ctx, state="open", page=1, per_page=20):
        items = []
        for i, row in enumerate(self._rows(ctx), start=1):
            number = str(row.get("number") or row.get("编号") or i).strip()
            items.append(normalise(self.name, {
                "number": number,
                "title": row.get("title") or row.get("标题") or "",
                "body": row.get("body") or row.get("描述") or "",
                "state": row.get("state") or row.get("状态") or "open",
                "updated_at": row.get("updated_at") or "",
                "html_url": "",
            }))
        if state in {"open", "closed"}:
            items = [x for x in items if x["state"] == state]
        return items, len(items)

    def get_issue(self, ctx, number: str):
        for item in self.list_issues(ctx, state="all")[0]:
            if item["number"] == str(number).strip():
                return item
        raise IssueError("issue_not_found", f"表格里没有编号 {number}", 404)
```

注册后，项目里加一条 `{source: "excel", repo: "C:\\data\\工单.xlsx", label: "产品台账"}`，
就能在拉取弹窗里看到表格里的每一行，导入后是普通工单（后续流水线一样跑）。

## 五、容易踩的坑

- **别在 `Source` 里做存储**：工单落盘、去重、同步冲突都由 `service` 管，源只管取数。
- **编号一律转字符串**：Gitee 是 `IL47E8`，GitHub 是整数，Excel 可能是 `1`；统一 `str()`。
- **`list_issues` 返回本页条数**，不是总数；分页由调用方传 `page` / `per_page`。
- **异常只抛 `IssueError`**：其它异常会被当成 500 直接甩给用户，没有可执行提示。
- **凭证不要进 URL / 日志**：Gitee 用 query token 是它的接口要求，其它源尽量放 header。
- **同步靠 `get_issue`**：远程改了标题/正文，同步时调的就是这个方法，别让 `list_issues` 和数据源不一致。
- **换源不串号**：工单 `source.key`（源指纹）和 `source.source_label` 一起落盘，同步按 key 走；
  两个源都有 #12 也不会串，同批导入同号跨源会报 `issue_id_conflict`。

## 六、多源：一个项目配多个源

一个项目可以同时接几个源（Gitee 仓库 + 本地台账，或者两张不同的表）。配置存在项目上：

```json
"issueSources": [
  {"key": "a1b2c3d4", "source": "gitee", "repo": "",        "token": "", "label": "主仓库"},
  {"key": "e5f6a7b8", "source": "excel", "repo": "C:\\data\\工单.xlsx", "token": "", "label": "产品台账"}
]
```

- `key` = `sha1("源名|地址")[:8]`，由 `service._source_key()` 算；前端不用自己算，后端
  `_normalise_sources()` 会补齐。**改配置、调顺序都不会变**，因此工单能一直找到自己的源。
- `label` 是界面上显示的名字（拉取列表每条前面的标签、同步结果里的源列）。不填就显示
  「源名 · 位置」，文件源显示文件名。
- 读的方向只有两个函数：`project_sources(project)` 拿全部，`_pick_source(project, source, key)`
  拿一条（`key` 精确，`source` 按类型取第一条，都没给就第一条）。两者都会回落到老的单源字段。
- 拉取：`source="all"` 逐源各拉第一页后合并，按 `updated_at` 倒序；返回里 `sources` 是每源条数，
  `errors` 是坏掉的源（比如表格被移走），一条坏不影响其它条。
- 导入：`items: [{key, number}]`，每条按自己的 key 落到对应的源；老的 `numbers: [...]` 仍可用，
  表示全用请求里的 `source`/`key`（都不给就是第一条源）。
- 同步：`sync_all_issues(source="all")` 全部刷一遍；给 `key` 就只刷这个源来的工单。
- 判定「已导入」用 `(key, number)`：两个源都有 12 号，是两条不同工单，不冲突也不算重复。
- 会话侧：`source_add` 是「追加或更新一条」，同一个 `key` 再说不覆盖 token 以外的东西；
  用户说「去掉某个源」目前要手动在项目设置里删，没有对话动作。

写测试照 `tests/test_factory_sources_multi.py`：一个 gitee（假 list/get）+ 一个真 CSV，
覆盖合并拉取、坏源隔离、按 key 导入、同号冲突、按 key 同步。
