"""把连接器当工单源：项目里只写实例 id，凭证和地址都从连接器来。

不打真接口：临时目录里放一个假类型的连接器插件（实现了 issues/issue），
再放一个不实现这两个函数的类型，验证「能拉」和「明确报不支持」两种路径。
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from autoloop import connectors as C
from autoloop.factory import sources
from autoloop.factory.service import FactoryService
from autoloop.factory.sources.base import IssueError

PLUGIN = '''
TYPE = {"label": "假工单系统", "baseUrl": "https://fake.example/api", "auth": "token",
        "kinds": [{"id": "i", "label": "Issue"}]}

ROWS = [
    {"number": "F-1", "title": "假的一条", "body": "正文一", "state": "open",
     "html_url": "https://fake.example/F-1", "updated_at": "2026-12-20T10:00:00+08:00",
     "assignee": {"login": "alice"}, "labels": [{"name": "bug"}], "comments": 2},
    {"number": "F-2", "title": "假的第二条", "body": "正文二", "state": "open",
     "html_url": "https://fake.example/F-2", "updated_at": "2026-12-19T10:00:00+08:00",
     "assignee": [], "labels": [], "comments": 0},
]


def probe(ctx):
    return [{"key": "reach", "label": "连通", "ok": True, "detail": "假实现"}]


def issues(ctx, repo="", state="open", page=1, per_page=20):
    rows = list(ROWS)
    if state in {"open", "closed"}:
        rows = [r for r in rows if r["state"] == state]
    return rows


def issue(ctx, repo, number):
    for row in ROWS:
        if str(row["number"]) == str(number):
            return dict(row)
    raise ctx.error("connector_not_found", "没有这条", "换个编号")


def search(ctx, kind, q, limit=20):
    return []


def resolve(ctx, kind, key):
    return ctx.ref(kind, str(key))


def detail(ctx, kind, key, with_comments=False):
    return {"ref": f"{ctx.id}:{kind}:{key}", "label": str(key), "body": "", "comments": []}
'''

PLUGIN_NO_ISSUES = '''
TYPE = {"label": "只能搜不能列", "baseUrl": "https://x.example", "auth": "token",
        "kinds": [{"id": "i", "label": "Issue"}]}


def probe(ctx):
    return []


def search(ctx, kind, q, limit=20):
    return []


def resolve(ctx, kind, key):
    return ctx.ref(kind, str(key))


def detail(ctx, kind, key, with_comments=False):
    return {"ref": f"{ctx.id}:{kind}:{key}", "label": str(key), "body": "", "comments": []}
'''


def _instance(home: Path, cid: str, typ: str, default_repo: str = "team/repo") -> None:
    d = home / "connectors" / cid
    d.mkdir(parents=True, exist_ok=True)
    (d / "connector.json").write_text(json.dumps({
        "id": cid, "name": cid, "type": typ, "baseUrl": "",
        "defaultRepo": default_repo, "kinds": ["i"], "enabled": True}), encoding="utf-8")
    (d / "secret.json").write_text('{"token": "SECRET123"}', encoding="utf-8")


@pytest.fixture()
def home(tmp_path: Path, monkeypatch):
    plugins = tmp_path / "plugins"
    (plugins / "fakeiss").mkdir(parents=True)
    (plugins / "fakeiss" / "connector.py").write_text(PLUGIN, encoding="utf-8")
    (plugins / "noissue").mkdir(parents=True)
    (plugins / "noissue" / "connector.py").write_text(PLUGIN_NO_ISSUES, encoding="utf-8")

    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path))
    monkeypatch.setenv("AUTOLOOP_CONNECTOR_DIRS", str(plugins))
    C.clear_cache()
    C.reload_plugins()
    _instance(tmp_path, "fake", "fakeiss")
    _instance(tmp_path, "plain", "noissue")
    yield tmp_path
    C.clear_cache()
    C.reload_plugins()


def _source() -> sources.Source:
    return sources.get("connector")


def test_registered_as_source():
    assert "connector" in sources.names()


def test_resolve_takes_repo_and_credentials_from_connector(home):
    ctx = _source().resolve("", "fake")
    assert ctx["provider"] == "connector"
    assert ctx["connector"] == "fake"
    # 没写仓库就用连接器的默认仓库
    assert ctx["repo_path"] == "team/repo"
    # 令牌不进 ctx：取数时才由内核注入，免得被写进日志或工单
    assert ctx["token"] == ""


def test_repo_can_be_overridden_per_source(home):
    ctx = _source().resolve("", "fake#other/thing")
    assert ctx["connector"] == "fake"
    assert ctx["repo_path"] == "other/thing"


def test_missing_connector_is_reported(home):
    with pytest.raises(IssueError) as err:
        _source().resolve("", "nope")
    assert "没有连接器" in err.value.message


def test_type_without_issues_function_is_reported(home):
    ctx = _source().resolve("", "plain")
    with pytest.raises(IssueError) as err:
        _source().list_issues(ctx)
    assert "不支持 issues" in err.value.message


def test_list_and_get_normalised(home):
    ctx = _source().resolve("", "fake")
    rows, total = _source().list_issues(ctx, state="open", page=1, per_page=20)
    assert total == 2
    first = rows[0]
    assert first["number"] == "F-1"
    assert first["title"] == "假的一条"
    assert first["url"] == "https://fake.example/F-1"
    assert first["assignee"] == "alice"
    assert first["labels"] == ["bug"]
    assert first["source"] == "connector"

    one = _source().get_issue(ctx, "#F-2")
    assert one["number"] == "F-2"
    assert one["url"] == "https://fake.example/F-2"


def test_service_lists_issues_from_connector_source(home, tmp_path):
    """项目里只写 {source: connector, repo: fake}，令牌一个字都不用填。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True,
                   capture_output=True)
    (repo / "README.md").write_text("demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t.t",
                    "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t.t",
                    "commit", "-m", "init"], check=True, capture_output=True)
    svc = FactoryService(tmp_path / "factory", python_venv="")
    svc.create_project({"id": "demo", "name": "demo", "repo": str(repo),
                        "issueSources": [{"source": "connector", "repo": "fake"}]})
    payload = svc.gitee_issues("demo", state="open", page=1)
    assert payload["source"] == "connector"
    assert payload["count"] == 2
    assert [x["number"] for x in payload["issues"]] == ["F-1", "F-2"]
    assert payload["issues"][0]["source_key"] == payload["key"]

    project = svc.store.load_project("demo")
    rows = svc.project_sources(project)
    # 存下来的只有源名和实例 id，没有令牌
    assert rows[0]["source"] == "connector"
    assert rows[0]["token"] == ""


def test_issue_connectors_lists_only_capable_ones(home):
    listed = {row["id"] for row in FactoryService.issue_connectors()}
    assert "fake" in listed
    # 只能搜、不能列 issue 的类型不该出现在候选里：选了也拉不到
    assert "plain" not in listed

