"""一个项目配多个工单源：全部拉取合并、按源导入、按源同步。

不打真 Gitee：list/get 换成字典；Excel 用临时 CSV 当真表。
"""

from __future__ import annotations

import csv
import subprocess
from pathlib import Path

import pytest

from autoloop.factory import issues
from autoloop.factory import sources
from autoloop.factory.service import FactoryService, _normalise_sources, _source_key

GITEE_ISSUES = {
    "IL1": {"number": "IL1", "title": "Gitee 一条", "body": "来自 gitee",
            "state": "open", "updated_at": "2026-12-10T10:00:00+08:00",
            "url": "https://gitee.com/autoloop_goal/autoloop/issues/IL1", "labels": []},
    "IL2": {"number": "IL2", "title": "Gitee 两条", "body": "也来自 gitee",
            "state": "open", "updated_at": "2026-12-19T09:00:00+08:00",
            "url": "https://gitee.com/autoloop_goal/autoloop/issues/IL2", "labels": []},
}


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t",
                           "-c", "user.email=t@t.t", *args],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr or proc.stdout)
    return proc.stdout.strip()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-b", "main")
    _git(path, "remote", "add", "origin",
         "https://zhoubaochen:fake-token@gitee.com/autoloop_goal/autoloop.git")
    (path / "README.md").write_text("demo\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "init")
    return path


@pytest.fixture()
def sheet(tmp_path: Path) -> Path:
    path = tmp_path / "tickets.csv"
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=["number", "title", "body", "state", "updated_at"])
        writer.writeheader()
        writer.writerows([
            {"number": "E-001", "title": "表格一条", "body": "来自表格",
             "state": "open", "updated_at": "2026-12-18T10:00:00+08:00"},
            {"number": "E-002", "title": "表格两条", "body": "也来自表格",
             "state": "open", "updated_at": "2026-12-16T10:00:00+08:00"},
        ])
    return path


def _fake_list(ctx, state="open", page=1, per_page=20):
    """只有 gitee 走假数据，其它源（本地表格）走真实现。"""
    if ctx.get("provider") != "gitee":
        return sources.get(ctx["provider"]).list_issues(ctx, state=state, page=page, per_page=per_page)
    items = [dict(v) for v in GITEE_ISSUES.values()]
    if state in {"open", "closed"}:
        items = [x for x in items if x["state"] == state]
    return items, len(items)


def _fake_get(ctx, number):
    if ctx.get("provider") != "gitee":
        return sources.get(ctx["provider"]).get_issue(ctx, number)
    return dict(GITEE_ISSUES[str(number)])


@pytest.fixture()
def svc(tmp_path: Path, repo: Path, sheet: Path, monkeypatch) -> FactoryService:
    monkeypatch.setattr(issues, "list_issues", _fake_list)
    monkeypatch.setattr(issues, "get_issue", _fake_get)
    service = FactoryService(tmp_path / "factory", python_venv="")
    service.create_project({
        "id": "demo", "name": "demo", "repo": str(repo),
        "issueSources": [
            {"source": "gitee", "repo": "", "label": "主仓库"},
            {"source": "excel", "repo": str(sheet), "label": "产品台账"},
        ],
    }, actor="local")
    return service


def test_source_key_is_stable_and_ignores_order():
    a = _normalise_sources([{"source": "gitee", "repo": "a/b"},
                            {"source": "excel", "repo": "C:/x.csv"}])
    b = _normalise_sources([{"source": "excel", "repo": "C:/x.csv"},
                            {"source": "gitee", "repo": "a/b"}])
    # 顺序按配置来，但同一个源的 key 跟顺序无关
    assert {x["key"] for x in a} == {x["key"] for x in b}
    assert next(x["key"] for x in a if x["source"] == "gitee") == \
        next(x["key"] for x in b if x["source"] == "gitee")
    assert _source_key("Gitee", "A/B") == _source_key("gitee", " a/b ")
    # 同一源同一地址重复配只留一条
    dup = _normalise_sources([{"source": "gitee", "repo": "a/b"},
                              {"source": "gitee", "repo": "a/b", "token": "t"}])
    assert len(dup) == 1


def test_project_sources_falls_back_to_legacy_fields(svc: FactoryService):
    # 老项目的记录里只有单源三个字段，没有 issueSources
    rows = svc.project_sources({"repo": "", "issueSource": "github",
                                "issueRepo": "o/r", "issueToken": "tk"})
    assert len(rows) == 1
    assert rows[0]["source"] == "github" and rows[0]["repo"] == "o/r"
    assert rows[0]["token"] == "tk"
    assert rows[0]["key"] == _source_key("github", "o/r")


def test_list_all_sources_merges_with_labels(svc: FactoryService):
    data = svc.gitee_issues("demo", state="open", source="all")
    numbers = {x["number"] for x in data["issues"]}
    assert numbers == {"IL1", "IL2", "E-001", "E-002"}
    labels = {x["number"]: x["source_label"] for x in data["issues"]}
    assert labels["IL1"] == "主仓库"
    assert labels["E-001"] == "产品台账"
    # 每条都带自己的 key，且按更新时间倒序
    keys = {x["number"]: x["source_key"] for x in data["issues"]}
    assert keys["E-001"] and keys["E-001"] != keys["IL1"]
    assert [x["number"] for x in data["issues"]] == ["IL2", "E-001", "E-002", "IL1"]
    assert {s["source"] for s in data["sources"]} == {"gitee", "excel"}


def test_one_broken_source_does_not_block_others(svc: FactoryService, tmp_path: Path):
    rows = svc.project_sources(svc.store.load_project("demo"))
    rows[1]["repo"] = str(tmp_path / "gone.csv")
    svc.update_project("demo", {"issueSources": rows})
    data = svc.gitee_issues("demo", state="open", source="all")
    assert {x["number"] for x in data["issues"]} == {"IL1", "IL2"}
    assert len(data["errors"]) == 1
    assert data["errors"][0]["source"] == "excel"


def test_import_targets_the_right_source(svc: FactoryService):
    rows = svc.project_sources(svc.store.load_project("demo"))
    excel_key = next(r["key"] for r in rows if r["source"] == "excel")
    result = svc.import_issues("demo", [{"key": excel_key, "number": "E-001"}], actor="local")
    assert result["created"] == ["issue_E-001"]
    ticket = svc.store.load_ticket("demo", "issue_E-001")
    assert ticket["source"]["provider"] == "excel"
    assert ticket["source"]["key"] == excel_key
    assert ticket["source"]["source_label"] == "产品台账"
    assert ticket["title"] == "表格一条"
    # 再导一次：同源同号跳过，不报冲突
    again = svc.import_issues("demo", [{"key": excel_key, "number": "E-001"}], actor="local")
    assert again["created"] == [] and again["skipped"][0]["ticket"] == "issue_E-001"


def test_import_same_number_from_two_sources_conflicts(svc: FactoryService, tmp_path: Path):
    # 造一条和 gitee 同号的表格数据
    path = tmp_path / "same.csv"
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=["number", "title", "body", "state"])
        writer.writeheader()
        writer.writerow({"number": "IL1", "title": "撞号", "body": "", "state": "open"})
    rows = svc.project_sources(svc.store.load_project("demo"))
    rows.append({"key": "", "source": "excel", "repo": str(path), "token": "", "label": "同号表"})
    svc.update_project("demo", {"issueSources": rows})
    keys = [r["key"] for r in svc.project_sources(svc.store.load_project("demo"))]
    with pytest.raises(Exception) as ei:
        svc.import_issues("demo", [{"key": keys[0], "number": "IL1"},
                                   {"key": keys[2], "number": "IL1"}], actor="local")
    assert getattr(ei.value, "code", "") == "issue_id_conflict"


def test_sync_all_can_target_one_source(svc: FactoryService):
    rows = svc.project_sources(svc.store.load_project("demo"))
    excel_key = next(r["key"] for r in rows if r["source"] == "excel")
    svc.import_issues("demo", [{"key": excel_key, "number": "E-001"}], actor="local")
    svc.import_issues("demo", ["IL1"], actor="local")

    one = svc.sync_all_issues("demo", key=excel_key, actor="local")
    assert [r["ticket"] for r in one["results"]] == ["issue_E-001"]
    assert one["results"][0]["key"] == excel_key

    both = svc.sync_all_issues("demo", source="all", actor="local")
    assert {r["ticket"] for r in both["results"]} == {"issue_E-001", "issue_IL1"}
