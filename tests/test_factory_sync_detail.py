"""同步 issue 的结果要能说清「哪条、为什么」，别只给个总数。"""
import pytest

from autoloop.factory import service as svc_mod
from autoloop.factory.service import FactoryError


def _rows(monkeypatch, svc, outcome_map):
    monkeypatch.setattr(svc, "sync_issue",
                        lambda pid, tid, force=False, actor="local": outcome_map[tid])


def test_merged_ticket_counts_as_skipped(monkeypatch, tmp_path):
    svc = object.__new__(svc_mod.FactoryService)
    svc.store = type("S", (), {
        "load_project": staticmethod(lambda pid: {"id": pid}),
        "list_tickets": staticmethod(lambda pid: [
            {"id": "t1", "title": "已合并的单", "source": {"kind": "issue"}},
        ]),
    })()

    def boom(pid, tid, force=False, actor="local"):
        raise FactoryError("ticket_merged", "已合并的工单只留档，不再同步", "", 409)

    monkeypatch.setattr(svc, "sync_issue", boom)
    out = svc.sync_all_issues("p1")
    assert out["failed"] == 0
    assert out["skipped"] == 1
    row = out["results"][0]
    assert row["outcome"] == "skipped"
    assert row["title"] == "已合并的单"
    assert "已合并" in row["message"]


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
