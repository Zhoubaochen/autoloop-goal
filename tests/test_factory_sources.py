"""工单来源插件化：注册表、GitHub 适配、老工单兼容。

不联网：HTTP 层换成假函数，验证的是我们自己的判定与错误映射。
"""

from __future__ import annotations

import pytest

from autoloop.factory import issues as compat
from autoloop.factory import sources
from autoloop.factory.sources import base as sbase
from autoloop.factory.sources import github as gh
from autoloop.factory.sources import gitee as gt


def test_unknown_source_lists_available():
    with pytest.raises(compat.IssueError) as ei:
        sources.get("company")
    assert ei.value.code == "issue_source_unknown"
    assert "company" in ei.value.message
    assert "gitee" in ei.value.message and "github" in ei.value.message


def test_available_has_gitee_and_github():
    rows = sources.available()
    # connector 是「借连接器实例当工单源」，跟内置的 gitee/github/excel 并列
    assert [r["name"] for r in rows] == ["gitee", "github", "excel", "connector"]
    assert all(r["label"] for r in rows)


def test_compat_layer_defaults_to_gitee():
    """老调用点传不带 provider 的 ctx（例如老工单），要按 gitee 走。"""
    assert isinstance(compat._provider_of({}), gt.GiteeSource)
    assert isinstance(compat._provider_of({"provider": "github"}), gh.GitHubSource)


def _row(number, title="t", **extra):
    row = {"number": number, "title": title, "body": "b", "state": "open",
           "updated_at": "2026-12-01T00:00:00Z",
           "html_url": f"https://github.com/o/r/issues/{number}",
           "labels": [{"name": "bug"}], "user": {"login": "u"}, "comments": 0}
    row.update(extra)
    return row


def test_github_list_filters_pull_requests(monkeypatch):
    rows = [_row(1), _row(2, pull_request={"url": "x"}), _row(3)]
    monkeypatch.setattr(gh, "http_json", lambda url, headers=None, timeout=None: (rows, {}))
    src = gh.GitHubSource()
    ctx = src.resolve("", explicit="github.com/o/r")
    items, total = src.list_issues(ctx)
    assert [i["number"] for i in items] == ["1", "3"]
    assert total == 2
    assert items[0]["source"] == "github" and items[0]["labels"] == ["bug"]


def _raise(status, resp_headers=None, detail=""):
    def _call(url, headers=None, timeout=None):
        err = sbase.IssueError("issue_http_error", f"{status}: {detail}", 400)
        err.http_status = status
        err.detail = detail
        err.headers = resp_headers or {}
        raise err
    return _call


def test_github_401_is_token_invalid(monkeypatch):
    monkeypatch.setattr(gh, "http_json", _raise(401))
    src = gh.GitHubSource()
    ctx = src.resolve("", explicit="github.com/o/r")
    with pytest.raises(compat.IssueError) as ei:
        src.list_issues(ctx)
    assert ei.value.code == "issue_token_invalid"


def test_github_rate_limit_reports_actionable_error(monkeypatch):
    monkeypatch.setattr(gh, "http_json",
                        _raise(403, {"X-RateLimit-Remaining": "0"}))
    src = gh.GitHubSource()
    ctx = src.resolve("", explicit="github.com/o/r")
    with pytest.raises(compat.IssueError) as ei:
        src.list_issues(ctx)
    assert ei.value.code == "issue_rate_limited"
    assert "token" in ei.value.hint.lower()


def test_github_anonymous_resolve_is_allowed(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    ctx = gh.GitHubSource().resolve("", explicit="github.com/o/r")
    assert ctx["provider"] == "github"
    assert ctx["repo_path"] == "o/r"
    assert ctx["token"] == ""


def test_gitee_still_requires_token(monkeypatch):
    monkeypatch.delenv("GITEE_TOKEN", raising=False)
    monkeypatch.delenv("GITEE_ACCESS_TOKEN", raising=False)
    with pytest.raises(compat.IssueError) as ei:
        gt.GiteeSource().resolve("", explicit="gitee.com/o/r")
    assert ei.value.code == "issue_token_missing"


def test_resolve_rejects_wrong_host():
    with pytest.raises(compat.IssueError) as ei:
        gt.GiteeSource().resolve("", explicit="github.com/o/r")
    assert ei.value.code == "issue_repo_invalid"


def test_project_token_beats_remote_token():
    ctx = gt.GiteeSource().resolve("", explicit="gitee.com/o/r", token="from-project")
    assert ctx["token"] == "from-project"
