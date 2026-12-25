"""本地表格（Excel / CSV）工单来源。

没有网络、没有凭证：一张表就是一套工单。项目里 `issueSource=excel`、
`issueRepo` 填表格的绝对路径即可。

列名认英文也认中文（大小写、空格不敏感）：

| 字段 | 可用的列名 |
|---|---|
| 编号 | number / id / 编号 |
| 标题 | title / 标题 / 名称 |
| 正文 | body / 描述 / 正文 / 内容 |
| 状态 | state / status / 状态（open/closed；关闭、完成、已完成、已关闭 也算 closed） |
| 更新时间 | updated_at / updated / 更新时间 |
| 链接 | url / html_url / 链接 |
| 标签 | labels / 标签（逗号或分号分隔） |
| 提单人 | user / reporter / 提出人 / 提单人 |
| 负责人 | assignee / owner / 负责人 / 处理人 / 经办人 / 指派给 |

编号为空时用行号（从 1 开始）。state 为空按 open；状态列写「进行中」「待评审」这类
中文时，open/closed 用于筛选，原文会原样进工单的「issue 状态」。
"""

from __future__ import annotations

import csv
from pathlib import Path

from .base import IssueError, Source, normalise

SUPPORTED = {".csv", ".xlsx", ".xlsm"}

ALIASES = {
    "number": ("number", "id", "no", "编号", "序号"),
    # 排期表/需求表里"这件事是什么"常写成模块、事项、任务、功能，不能只认标题
    "title": ("title", "name", "标题", "名称", "标题/需求", "模块", "事项", "任务", "功能", "需求"),
    "body": ("body", "desc", "description", "content", "描述", "正文", "内容", "详情"),
    "state": ("state", "status", "状态"),
    "updated_at": ("updated_at", "updated", "更新时间", "更新日期", "修改时间"),
    "url": ("url", "html_url", "link", "链接", "地址"),
    "labels": ("labels", "tags", "标签"),
    "user": ("user", "reporter", "提出人", "提单人", "owner", "负责人", "处理人"),
    "assignee": ("assignee", "owner", "负责人", "处理人", "经办人", "指派给"),
}

CLOSED_WORDS = {"closed", "close", "done", "已关闭", "关闭", "已完成", "完成", "已解决", "已修复"}
OPEN_WORDS = {"open", "opened", "new", "待处理", "进行中", "打开", "未开始"}


def _pick(row: dict, key: str, default: str = "") -> str:
    for name in ALIASES.get(key, ()):  # 别名顺序即优先级
        if name in row:
            value = row.get(name)
            if value is None:
                continue
            text = str(value).strip()
            if text:
                return text
    return default


def _state(text: str) -> str:
    raw = str(text or "").strip().lower()
    if not raw:
        return "open"
    if raw in CLOSED_WORDS:
        return "closed"
    if raw in OPEN_WORDS:
        return "open"
    # 认不出的状态（自定义流程里的「待评审」之类）按 open 算，否则在「开放」筛选里整批消失；
    # 原文由 normalise 的 state_text 原样带出去
    return "open"


class ExcelSource(Source):
    name = "excel"
    label = "本地 Excel / CSV"
    hosts: tuple[str, ...] = ()

    # ---- 认文件 ----
    def resolve(self, repo_path: str, explicit: str = "", token: str = "") -> dict:
        raw = str(explicit or "").strip().strip('"').strip("'")
        if not raw:
            raise IssueError("issue_repo_invalid", "没填表格路径", 400,
                             "项目设置里「工单源」选本地 Excel / CSV，再把表格绝对路径填到地址栏")
        path = Path(raw).expanduser()
        if not path.is_file():
            raise IssueError("issue_repo_invalid", f"文件不存在：{path}", 400,
                             "填本机上 .xlsx / .csv 的绝对路径，例如 D:\\data\\工单.xlsx")
        if path.suffix.lower() not in SUPPORTED:
            raise IssueError("issue_repo_invalid",
                             f"只支持 csv / xlsx：{path.suffix or '（无扩展名）'}", 400,
                             "另存为 .csv 或 .xlsx 再试")
        ctx = {"provider": self.name, "host": "local",
               "owner": path.parent.name or "local", "repo": path.name,
               "repo_path": str(path), "token": "", "remote": "",
               "path": str(path)}
        self._rows(ctx)  # 提前打开一次，列不对/文件坏了直接报错
        return ctx

    # ---- 读表 ----
    def _rows(self, ctx: dict) -> list[dict]:
        path = Path(ctx.get("path") or ctx.get("repo_path") or "")
        if not path.is_file():
            raise IssueError("issue_not_found", f"表格不见了：{path}", 404,
                             "确认文件没被移动或改名")
        if path.suffix.lower() == ".csv":
            try:
                with path.open(newline="", encoding="utf-8-sig") as fh:
                    reader = csv.DictReader(fh)
                    return [{(k or "").strip().lower(): v for k, v in row.items()}
                            for row in reader]
            except UnicodeDecodeError as exc:
                raise IssueError("issue_bad_json", "CSV 编码不是 UTF-8", 400,
                                 "用 Excel 另存为「CSV UTF-8」，或改用 xlsx") from exc
        try:
            from openpyxl import load_workbook
        except ImportError as exc:  # pragma: no cover - 环境问题
            raise IssueError("issue_dependency_missing", "读 xlsx 需要 openpyxl", 400,
                             "pip install openpyxl，或把表格另存为 csv") from exc
        try:
            wb = load_workbook(path, read_only=True, data_only=True)
        except Exception as exc:  # noqa: BLE001 - 坏文件 / 加密 / 不是 xlsx
            raise IssueError("issue_bad_json", f"打不开这个表格：{type(exc).__name__}", 400,
                             "确认它是正常的 xlsx，或另存一份再试") from exc
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        wb.close()
        if not rows:
            return []
        head = [str(c or "").strip().lower() for c in rows[0]]
        out = []
        for row in rows[1:]:
            if row is None or all(c in (None, "") for c in row):
                continue
            out.append({h: v for h, v in zip(head, row) if h})
        return out

    def _items(self, ctx: dict) -> list[dict]:
        items = []
        for index, row in enumerate(self._rows(ctx), start=1):
            number = _pick(row, "number", str(index))
            state_raw = _pick(row, "state")
            items.append(normalise(self.name, {
                "number": number,
                "title": _pick(row, "title", f"第 {index} 行"),
                "body": _pick(row, "body"),
                "state": _state(state_raw),
                # 表里写「进行中」「待评审」这种就别只当 open/closed 用，原文留给工单展示
                "state_name": state_raw,
                "updated_at": _pick(row, "updated_at"),
                "html_url": _pick(row, "url"),
                "labels": [x for x in str(row.get("labels") or row.get("标签") or "").replace(";", ",").split(",") if x.strip()],
                "user": _pick(row, "user"),
                "assignee": _pick(row, "assignee"),
            }))
        return items

    def list_issues(self, ctx: dict, state: str = "open", page: int = 1,
                    per_page: int = 20) -> tuple[list[dict], int]:
        items = self._items(ctx)
        if state in {"open", "closed"}:
            items = [x for x in items if x["state"] == state]
        # 表格源按更新时间倒序，没有时间的排后面，保持行序稳定
        items.sort(key=lambda x: (x.get("updated_at") or ""), reverse=True)
        page = max(1, int(page or 1))
        per_page = min(200, max(1, int(per_page or 20)))
        start = (page - 1) * per_page
        return items[start:start + per_page], len(items)

    def get_issue(self, ctx: dict, number: str) -> dict:
        want = str(number or "").strip().lstrip("#")
        if not want:
            raise IssueError("issue_number_invalid", "issue 编号不能为空", 400)
        for item in self._items(ctx):
            if item.get("number") == want:
                return item
        raise IssueError("issue_not_found", f"表格里没有编号 {want} 的行", 404,
                         "看看编号列是不是被改过，或那一行被删了")
