"""Gitee issue 当工单来源：来源标记、导入去重、同步覆盖与冲突。

不打真的 Gitee：把取数函数换成字典，验证的是我们自己的判定逻辑。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from autoloop.factory import issues as gitee
from autoloop.factory.service import FactoryError, FactoryService

CTX = {"host": "gitee.com", "owner": "autoloop_goal", "repo": "autoloop",
       "repo_path": "autoloop_goal/autoloop", "token": "fake-token"}

REMOTE: dict[str, dict] = {}


def _issue(number: str, title: str, body: str, state: str = "open") -> dict:
    return {"number": number, "title": title, "body": body, "state": state,
            "updated_at": "2026-12-01T10:00:00+08:00",
            "url": f"https://gitee.com/autoloop_goal/autoloop/issues/{number}",
            "labels": [], "user": "zhoubaochen", "comments": 0}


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
    (path / "README.md").write_text("demo\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "init")
    return path


@pytest.fixture()
def svc(tmp_path: Path, repo: Path, monkeypatch) -> FactoryService:
    REMOTE.clear()
    REMOTE.update({"1": _issue("1", "登录页 500", "点登录报 500\r\n抓包看是 userId 为空"),
                   "2": _issue("2", "导出按钮无效", "点导出没反应")})
    monkeypatch.setattr(gitee, "get_issue", lambda ctx, n: dict(REMOTE[str(n)]))
    monkeypatch.setattr(gitee, "list_issues",
                        lambda ctx, state="open", page=1, per_page=20: (
                            [dict(v) for v in sorted(REMOTE.values(), key=lambda x: str(x["number"]), reverse=True)],
                            len(REMOTE)))
    # 多源之后 _issue_ctx 多了一个 key 参数，假 ctx 也要收得住
    monkeypatch.setattr(FactoryService, "_issue_ctx",
                        lambda self, project, source="", key="": dict(CTX))
    # 拉列表改成按源列表走（_issue_ctxs），假源同样给一条
    monkeypatch.setattr(FactoryService, "_issue_ctxs",
                        lambda self, project, source="", key="": [
                            {"cfg": {"key": "k1", "source": "gitee", "repo": "",
                                     "token": "", "label": ""},
                             "ctx": {**CTX, "key": "k1", "label": "gitee"}}])
    service = FactoryService(tmp_path / "factory", python_venv="")
    service.create_project({"id": "demo", "name": "demo", "repo": str(repo)}, actor="local")
    return service


def test_parse_remote_reads_https_token_and_ssh_without():
    with_token = gitee.parse_remote("https://zhoubaochen:abc123@gitee.com/autoloop_goal/autoloop.git")
    assert with_token == {"host": "gitee.com", "owner": "autoloop_goal",
                           "repo": "autoloop", "token": "abc123"}
    plain = gitee.parse_remote("git@gitee.com:autoloop_goal/autoloop.git")
    assert plain["owner"] == "autoloop_goal" and plain["repo"] == "autoloop"
    assert plain["token"] == ""
    # 工单源现在不只 Gitee：GitHub 的 remote 也要认得出 host/owner/repo
    gh = gitee.parse_remote("git@github.com:Zhoubaochen/autoloop-goal.git")
    assert gh["host"] == "github.com" and gh["owner"] == "Zhoubaochen"
    assert gitee._clean_url("https://u:tok@gitee.com/a/b.git") == "https://***@gitee.com/a/b.git"


def test_issues_list_marks_imported(svc: FactoryService):
    first = svc.gitee_issues("demo", state="open")
    assert [x["number"] for x in first["issues"]] == ["2", "1"]
    assert all(x["ticket"] == "" for x in first["issues"])
    svc.import_issues("demo", [1], actor="local")
    again = svc.gitee_issues("demo", state="open")
    assert {x["number"]: x["ticket"] for x in again["issues"]} == {"1": "issue_1", "2": ""}


def test_import_creates_issue_ticket_and_skips_duplicate(svc: FactoryService):
    result = svc.import_issues("demo", ["#1", 2], actor="local")
    assert result["created"] == ["issue_1", "issue_2"]
    assert result["skipped"] == []
    ticket = svc.get_ticket("demo", "issue_1")["ticket"]
    assert ticket["title"] == "登录页 500"
    assert ticket["brief"] == "点登录报 500\n抓包看是 userId 为空"
    assert ticket["source"]["kind"] == "issue"
    assert ticket["source"]["issue"]["number"] == "1"
    # 摘要里也要带来源，列表页靠它标「源名 #1」；多源之后还要带 key 与源备注名
    summary = next(t for t in svc.get_project("demo")["tickets"] if t["id"] == "issue_1")
    assert summary["source"] == {"kind": "issue", "provider": "gitee", "number": "1",
                                 "key": summary["source"]["key"],
                                 "source_label": "",
                                 "url": "https://gitee.com/autoloop_goal/autoloop/issues/1",
                                 "state": "open",
                                 "state_text": "open",
                                 "assignee": "",
                                 "issue_updated_at": "2026-12-01T10:00:00+08:00",
                                 "synced_at": summary["source"]["synced_at"]}
    assert summary["source"]["key"], "摘要要带源 key，否则列表分不清两个同类型源"

    again = svc.import_issues("demo", [1], actor="local")
    assert again["created"] == [] and again["skipped"][0]["reason"] == "already"


def test_letter_number_issue_imports_and_syncs(svc: FactoryService):
    """Gitee 的编号是 IL32YO 这类字母数字串，不能按整数处理（真实缺陷回归）。"""
    REMOTE["IL32YO"] = _issue("IL32YO", "编辑工单面板还没接", "按钮只弹 toast")
    result = svc.import_issues("demo", ["#IL32YO"], actor="local")
    assert result["created"] == ["issue_IL32YO"]
    tid = "issue_IL32YO"
    assert svc.get_ticket("demo", tid)["ticket"]["source"]["issue"]["number"] == "IL32YO"
    REMOTE["IL32YO"] = _issue("IL32YO", "编辑工单面板还没接", "按钮只弹 toast（远程补充验收）")
    pulled = svc.sync_issue("demo", tid, actor="local")
    assert pulled["conflict"] is False and pulled["fields"] == ["brief"]
    assert svc.get_ticket("demo", tid)["ticket"]["brief"] == "按钮只弹 toast（远程补充验收）"


def test_import_carries_assignee_and_source_state(svc: FactoryService):
    """负责人和源头状态要跟 issue 一起进工单，列表才有「谁在管、源头什么状态」。"""
    REMOTE["3"] = {**_issue("3", "退款对账错行", "差一分钱", state="progressing"),
                   "assignee": {"login": "lixin", "name": "李欣"}}
    svc.import_issues("demo", [3], actor="local")
    ticket = svc.get_ticket("demo", "issue_3")["ticket"]
    assert ticket["assignee"] == "lixin"
    assert ticket["issueState"] == "progressing"
    summary = next(t for t in svc.get_project("demo")["tickets"] if t["id"] == "issue_3")
    assert summary["assignee"] == "lixin" and summary["issueState"] == "progressing"
    assert summary["source"]["assignee"] == "lixin"
    assert summary["source"]["state_text"] == "progressing"


def test_sync_reports_assignee_and_state_in_fields(svc: FactoryService):
    """源站换了负责人、关了单：同步要认出来，第二次不再重复报。"""
    REMOTE["5"] = _issue("5", "对账差一分", "差一分钱")
    svc.import_issues("demo", ["5"], actor="local")
    REMOTE["5"] = {**_issue("5", "对账差一分", "差一分钱", state="closed"),
                   "assignee": {"login": "lixin"}}
    first = svc.sync_issue("demo", "issue_5", actor="local")
    assert first["conflict"] is False
    assert sorted(first["fields"]) == ["assignee", "issueState"]
    again = svc.sync_issue("demo", "issue_5", actor="local")
    assert again["skipped"] is True and again["fields"] == []


def test_sync_updates_assignee_and_state_even_after_local_edit(svc: FactoryService):
    """负责人/状态是源的字段：本地改过标题也要跟着源走，但不许顺带覆盖本地标题。"""
    REMOTE["4"] = {**_issue("4", "导出超时", "十万行导出就断", state="open"),
                   "assignee": {"login": "lixin"}}
    svc.import_issues("demo", [4], actor="local")
    svc.update_ticket("demo", "issue_4", {"title": "导出超时（本地补充）"})
    REMOTE["4"] = {**_issue("4", "导出超时", "十万行导出就断", state="closed"),
                   "assignee": {"login": "wangfang"}}
    result = svc.sync_issue("demo", "issue_4", actor="local")
    assert result["conflict"] is True           # 标题冲突照旧拦住
    ticket = svc.get_ticket("demo", "issue_4")["ticket"]
    assert ticket["title"] == "导出超时（本地补充）"
    assert ticket["assignee"] == "wangfang" and ticket["issueState"] == "closed"
    # 再同步一次：源没变，不该再报源字段有变化
    again = svc.sync_issue("demo", "issue_4", actor="local")
    assert again["conflict"] is True and again["source_fields"] == []


def test_merged_ticket_still_syncs_source_content(svc: FactoryService):
    """已合并的单也要跟源更新：源上补了描述、改了标题，归档内容不能停在旧版。"""
    REMOTE["6"] = _issue("6", "归档单", "老单", state="closed")
    svc.import_issues("demo", ["6"], actor="local")
    ticket = svc.store.load_ticket("demo", "issue_6")
    ticket["status"] = "merged"
    svc.store.save_ticket(ticket)
    REMOTE["6"] = _issue("6", "归档单（远程改名了）", "老单补了复现步骤", state="closed")
    REMOTE["6"]["assignee"] = {"login": "lixin"}
    result = svc.sync_issue("demo", "issue_6", actor="local")
    assert result["conflict"] is False
    assert sorted(result["fields"]) == ["assignee", "brief", "title"]
    saved = svc.get_ticket("demo", "issue_6")["ticket"]
    assert saved["title"] == "归档单（远程改名了）"
    assert saved["brief"] == "老单补了复现步骤"
    assert saved["assignee"] == "lixin" and saved["issueState"] == "closed"
    # 再同步一次：源没变就该判没变化，别每次都算更新
    again = svc.sync_issue("demo", "issue_6", actor="local")
    assert again["skipped"] is True and again["fields"] == []


def test_manual_ticket_assignee_is_editable(svc: FactoryService):
    ticket = svc.create_ticket("demo", {"title": "手写一条", "acceptance": ["能跑"]}, actor="local")
    assert ticket["assignee"] == "" and ticket["issueState"] == ""
    svc.update_ticket("demo", ticket["id"], {"assignee": "lixin"})
    assert svc.get_ticket("demo", ticket["id"])["ticket"]["assignee"] == "lixin"


def test_manual_ticket_has_manual_source_and_cannot_sync(svc: FactoryService):
    ticket = svc.create_ticket("demo", {"title": "手写一条", "acceptance": ["能跑"]}, actor="local")
    assert ticket["source"] == {"kind": "manual"}
    summary = next(t for t in svc.get_project("demo")["tickets"] if t["id"] == ticket["id"])
    assert summary["source"] == {"kind": "manual"}
    with pytest.raises(FactoryError) as exc:
        svc.sync_issue("demo", ticket["id"])
    assert exc.value.code == "ticket_not_issue"


def test_sync_pulls_title_and_body(svc: FactoryService):
    svc.import_issues("demo", [1], actor="local")
    REMOTE["1"] = _issue("1", "登录页 500（已定位）", "userId 为空导致 500")
    result = svc.sync_issue("demo", "issue_1", actor="local")
    assert result["conflict"] is False
    assert sorted(result["fields"]) == ["brief", "title"]
    ticket = svc.get_ticket("demo", "issue_1")["ticket"]
    assert ticket["title"] == "登录页 500（已定位）"
    assert ticket["brief"] == "userId 为空导致 500"


def test_sync_refuses_when_local_edited_unless_forced(svc: FactoryService):
    svc.import_issues("demo", [1], actor="local")
    # 本地补了验收口径（改说明），算人工改动
    svc.update_ticket("demo", "issue_1", {"brief": "点登录报 500（本地补：只在 SSO 下复现）"})
    REMOTE["1"] = _issue("1", "登录页 500", "远程又改了描述")
    blocked = svc.sync_issue("demo", "issue_1", actor="local")
    assert blocked["conflict"] is True
    assert svc.get_ticket("demo", "issue_1")["ticket"]["brief"].startswith("点登录报 500（本地补")
    forced = svc.sync_issue("demo", "issue_1", force=True, actor="local")
    assert forced["conflict"] is False
    assert svc.get_ticket("demo", "issue_1")["ticket"]["brief"] == "远程又改了描述"


def test_sync_rejects_running_ticket(svc: FactoryService):
    svc.import_issues("demo", [2], actor="local")
    ticket = svc.store.load_ticket("demo", "issue_2")
    ticket["status"] = "implementing"
    svc.store.save_ticket(ticket)
    with pytest.raises(FactoryError) as exc:
        svc.sync_issue("demo", "issue_2")
    assert exc.value.code == "ticket_running"


def test_sync_all_reports_conflicts_and_errors(svc: FactoryService):
    svc.import_issues("demo", [1, 2], actor="local")
    svc.update_ticket("demo", "issue_1", {"brief": "本地改成别的说法"})
    REMOTE["1"] = _issue("1", "登录页 500", "远程新描述")
    svc.create_ticket("demo", {"title": "手写", "acceptance": []}, actor="local")
    result = svc.sync_all_issues("demo", actor="local")
    by_ticket = {r["ticket"]: r for r in result["results"]}
    assert set(by_ticket) == {"issue_1", "issue_2"}  # 人工工单不参与
    assert by_ticket["issue_1"]["conflict"] is True
    assert by_ticket["issue_2"]["fields"] == []  # 没改动就是跳过
    assert result["conflicts"] == 1 and result["updated"] == 0

# ---------- 拉取面板：勾选得能动 ----------

TPL = Path(__file__).resolve().parents[1] / "autoloop" / "templates" / "factory.html"


def test_issue_row_passes_number_as_string():
    """Gitee 的 issue 号是 IL47E8 这种带字母的，塞进 onclick 不加引号就是未定义变量：
    点一行报 ReferenceError，人只会觉得「选不了」。所以必须走 data 属性传字符串。"""
    html = TPL.read_text(encoding="utf-8")
    assert "toggleIssue(this.dataset.n)" in html
    assert "toggleIssue(${x.number})" not in html


def test_picking_issue_repaints_sheet():
    """勾选后弹层要重绘：选中状态与导入按钮都得变。签名里漏了 issuePick 就一动不动。"""
    html = TPL.read_text(encoding="utf-8")
    sig = html.split("function sheetSig()", 1)[1].split("function render()", 1)[0]
    assert "S.issuePick" in sig


def test_disabled_button_looks_disabled():
    """导入没勾选时是禁用态，样式得看得出来，否则人以为按钮坏了。"""
    html = TPL.read_text(encoding="utf-8")
    assert ".fx-sheet .btn:disabled" in html
