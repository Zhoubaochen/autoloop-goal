"""同步 issue 的结果要能说清「哪条、为什么」，别只给个总数。"""
import pytest

from autoloop.factory import service as svc_mod
from autoloop.factory.service import FactoryError


def _rows(monkeypatch, svc, outcome_map):
    monkeypatch.setattr(svc, "sync_issue",
                        lambda pid, tid, force=False, actor="local": outcome_map[tid])


def test_merged_ticket_is_synced_not_skipped(monkeypatch, tmp_path):
    """已合并的单也要跟着源刷新：它不再被当成「跳过」，源上补了描述这里得留档。"""
    svc = object.__new__(svc_mod.FactoryService)
    svc.store = type("S", (), {
        "load_project": staticmethod(lambda pid: {"id": pid}),
        "list_tickets": staticmethod(lambda pid: [
            {"id": "t1", "title": "已合并的单", "status": "merged",
             "source": {"kind": "issue", "issue": {"number": "I1"}}},
        ]),
    })()

    def boom(pid, tid, force=False, actor="local"):
        return {"ticket": {}, "fields": ["brief"], "conflict": False, "skipped": False,
                "source_fields": [], "message": ""}

    monkeypatch.setattr(svc, "sync_issue", boom)
    out = svc.sync_all_issues("p1")
    assert out["failed"] == 0 and out["skipped"] == 0
    row = out["results"][0]
    assert row["outcome"] == "updated"
    assert row["title"] == "已合并的单"


def test_real_error_still_fails_with_title(monkeypatch):
    svc = object.__new__(svc_mod.FactoryService)
    svc.store = type("S", (), {
        "load_project": staticmethod(lambda pid: {"id": pid}),
        "list_tickets": staticmethod(lambda pid: [
            {"id": "t2", "title": "网络坏了的单", "source": {"kind": "issue"}},
        ]),
    })()

    def boom(pid, tid, force=False, actor="local"):
        raise FactoryError("gitee_timeout", "Gitee 超时", "稍后重试", 502)

    monkeypatch.setattr(svc, "sync_issue", boom)
    out = svc.sync_all_issues("p1")
    assert out["failed"] == 1 and out["skipped"] == 0
    assert out["results"][0]["title"] == "网络坏了的单"
    assert out["results"][0]["message"] == "Gitee 超时"
    # 「怎么办」也要跟着回来：界面在失败那行下面直接写这句，别让人只看到一条红字
    assert out["results"][0]["hint"] == "稍后重试"


def test_missing_source_says_which_and_what_to_do():
    """源的 key 对不上时报错要指出「现在有哪些源」，不能只说「项目没配 gitee 源」。"""
    svc = object.__new__(svc_mod.FactoryService)
    project = {"id": "p1", "issueSources": [
        {"key": "k1", "source": "connector", "repo": "gitee", "label": "Gitee 连接器"},
        {"key": "k2", "source": "excel", "repo": "x.xlsx", "label": "台账"},
    ]}
    with pytest.raises(FactoryError) as e:
        svc._pick_source(project, "gitee", "gone")
    assert e.value.code == "issue_source_missing"
    assert "gone" in e.value.message
    assert e.value.hint                     # 得给下一步动作
    with pytest.raises(FactoryError) as e2:
        svc._pick_source(project, "gitee")
    assert "connector" in e2.value.message and "excel" in e2.value.message
    assert "gitee" in e2.value.message


def test_counts_split_by_outcome(monkeypatch):
    svc = object.__new__(svc_mod.FactoryService)
    svc.store = type("S", (), {
        "load_project": staticmethod(lambda pid: {"id": pid}),
        "list_tickets": staticmethod(lambda pid: [
            {"id": "a", "title": "A", "source": {"kind": "issue"}},
            {"id": "b", "title": "B", "source": {"kind": "issue"}},
            {"id": "c", "title": "C", "source": {"kind": "issue"}},
            {"id": "d", "title": "D", "source": {"kind": "manual"}},
        ]),
    })()
    monkeypatch.setattr(svc, "sync_issue",
                        lambda pid, tid, force=False, actor="local": {
                            "a": {"fields": ["title"]},
                            "b": {"conflict": True, "fields": ["brief"], "message": "本地改过"},
                            "c": {"fields": [], "skipped": True},
                        }[tid])
    out = svc.sync_all_issues("p1")
    assert out["total"] == 3          # 人工工单不参与
    assert out["updated"] == 1
    assert out["conflicts"] == 1
    assert out["unchanged"] == 1
    assert out["failed"] == 0
