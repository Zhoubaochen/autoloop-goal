"""本地 Excel / CSV 工单源：列表、单条、列名映射、状态归一、错误码。"""

from __future__ import annotations

import csv

import pytest

from autoloop.factory import sources
from autoloop.factory.sources import excel as ex
from autoloop.factory.sources.base import IssueError


def _write_csv(path, rows):
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    return path


@pytest.fixture()
def sheet(tmp_path):
    return _write_csv(tmp_path / "tickets.csv", [
        {"number": "E-001", "title": "导出", "body": "加导出按钮", "state": "open",
         "updated_at": "2026-12-18T10:00:00+08:00"},
        {"number": "E-002", "title": "连点", "body": "同步按钮连点", "state": "已关闭",
         "updated_at": "2026-12-17T10:00:00+08:00"},
        {"number": "", "title": "没编号", "body": "", "state": "", "updated_at": ""},
    ])


def test_registered():
    assert "excel" in sources.names()
    assert isinstance(sources.get("excel"), ex.ExcelSource)


def test_resolve_returns_path_ctx(sheet):
    ctx = sources.get("excel").resolve("", str(sheet))
    assert ctx["provider"] == "excel"
    assert ctx["path"] == str(sheet)
    assert ctx["repo"] == sheet.name
    assert ctx["token"] == ""


def test_resolve_rejects_missing_and_bad_suffix(tmp_path):
    src = sources.get("excel")
    with pytest.raises(IssueError) as ei:
        src.resolve("", str(tmp_path / "nope.csv"))
    assert ei.value.code == "issue_repo_invalid"
    bad = tmp_path / "x.txt"
    bad.write_text("a", encoding="utf-8")
    with pytest.raises(IssueError) as ei:
        src.resolve("", str(bad))
    assert ei.value.code == "issue_repo_invalid"


def test_list_normalises_rows(sheet):
    src = sources.get("excel")
    ctx = src.resolve("", str(sheet))
    items, total = src.list_issues(ctx, state="all")
    assert total == 3
    assert [x["number"] for x in items] == ["E-001", "E-002", "3"]
    assert items[1]["state"] == "closed"
    assert items[0]["title"] == "导出"
    assert items[0]["source"] == "excel"
    # 没填更新时间的排最后
    assert items[-1]["number"] == "3"


def test_state_filter_and_paging(sheet):
    src = sources.get("excel")
    ctx = src.resolve("", str(sheet))
    items, total = src.list_issues(ctx, state="open")
    assert total == 2
    assert {x["number"] for x in items} == {"E-001", "3"}
    page, total_all = src.list_issues(ctx, state="all", page=2, per_page=2)
    assert total_all == 3
    assert [x["number"] for x in page] == ["3"]


def test_get_issue_and_not_found(sheet):
    src = sources.get("excel")
    ctx = src.resolve("", str(sheet))
    item = src.get_issue(ctx, "#E-002")
    assert item["title"] == "连点" and item["state"] == "closed"
    with pytest.raises(IssueError) as ei:
        src.get_issue(ctx, "E-999")
    assert ei.value.code == "issue_not_found"


def test_chinese_headers(tmp_path):
    path = _write_csv(tmp_path / "cn.csv", [
        {"编号": "A-1", "标题": "中文表头", "描述": "正文", "状态": "进行中"},
    ])
    src = sources.get("excel")
    ctx = src.resolve("", str(path))
    items, _ = src.list_issues(ctx, state="all")
    assert items[0]["number"] == "A-1"
    assert items[0]["title"] == "中文表头"
    assert items[0]["body"] == "正文"
    assert items[0]["state"] == "open"


def test_xlsx_roundtrip(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    path = tmp_path / "t.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["number", "title", "body", "state", "updated_at"])
    ws.append(["X-1", "表格工单", "从 xlsx 读", "open", "2026-12-18"])
    wb.save(path)
    src = sources.get("excel")
    ctx = src.resolve("", str(path))
    item = src.get_issue(ctx, "X-1")
    assert item["title"] == "表格工单"
    assert item["updated_at"] == "2026-12-18"
