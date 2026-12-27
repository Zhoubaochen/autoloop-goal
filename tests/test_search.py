"""全局搜索：片段截取、五源分组、范围过滤、接口挂载。

这一层的价值全在"命中给人看什么"，所以只测三件能出错的事：
片段有没有带上下文、范围有没有被真的收住、一个源坏了会不会带塌别的源。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from autoloop.factory import search  # noqa: E402
from autoloop.factory.chats import ChatStore  # noqa: E402


def test_snippet_keeps_context_around_hit():
    text = "前" * 80 + "工单详情页增加文件树" + "后" * 80
    got = search.snippet(text, "工单详情页")
    assert "工单详情页" in got
    assert got.startswith("…") and got.endswith("…")
    # 命中词两边都要留点上下文，不能只剩四个字
    assert len(got) > len("工单详情页") + 40


def test_snippet_falls_back_to_head_when_no_hit():
    got = search.snippet("这是一段没有关键词的话", "不存在的词")
    assert got.startswith("这是一段")


def test_snippet_empty():
    assert search.snippet("", "x") == ""


def test_match_message_finds_latest_hit(tmp_path):
    store = ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create(title="t1", agent="", actor="me")["id"]
    store.append(cid, "user", "第一条提到告警网关", by="小周")
    store.append(cid, "bot", "第二条提到告警网关", by="agent")
    store.append(cid, "user", "跟这个无关", by="小周")
    hit = store.match_message(cid, "告警网关")
    assert hit is not None and "第二条" in hit["content"]      # 倒序取最近一条
    assert store.match_message(cid, "完全没有") is None


def test_match_message_escapes_wildcards(tmp_path):
    store = ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create(title="t2", agent="", actor="me")["id"]
    store.append(cid, "user", "普通的句子，没有百分号", by="me")
    # 不转义的话 "%" 会变成 LIKE 通配符，把整库都命中
    assert store.match_message(cid, "%") is None


def test_run_scope_only_returns_asked_kind(monkeypatch):
    monkeypatch.setattr(search, "_chats", lambda c, q, n: [{"kind": "chat", "title": "a"}])
    monkeypatch.setattr(search, "_tickets", lambda s, q, n: [{"kind": "ticket", "title": "b"}])
    monkeypatch.setattr(search, "_goals", lambda q, n: [{"kind": "goal", "title": "c"}])
    monkeypatch.setattr(search, "_rules", lambda q, n: [{"kind": "rule", "title": "d"}])
    monkeypatch.setattr(search, "_artifacts", lambda s, q, n: [{"kind": "artifact", "title": "e"}])
    got = search.run(None, None, "x", "ticket")
    assert [g["kind"] for g in got["groups"]] == ["ticket"]
    assert got["total"] == 1
    allkinds = search.run(None, None, "x", "")
    assert [g["kind"] for g in allkinds["groups"]] == list(search.SCOPES)


def test_run_survives_broken_source(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("这个库读不了")
    monkeypatch.setattr(search, "_chats", boom)
    monkeypatch.setattr(search, "_tickets", lambda s, q, n: [{"kind": "ticket", "title": "b"}])
    monkeypatch.setattr(search, "_goals", lambda q, n: [])
    monkeypatch.setattr(search, "_rules", lambda q, n: [])
    monkeypatch.setattr(search, "_artifacts", lambda s, q, n: [])
    got = search.run(None, None, "x", "")
    assert [g["kind"] for g in got["groups"]] == ["ticket"]   # 坏的那个源空着，别的照给


def test_run_ignores_blank_query(monkeypatch):
    called = []
    monkeypatch.setattr(search, "_chats", lambda *a, **k: called.append(1) or [])
    got = search.run(None, None, "   ", "")
    assert got["groups"] == [] and not called


def test_search_route_registered():
    # deferred_functions 里拿不到现成的 rule 串，直接对源码断言一次：
    # 这个接口是整块面板唯一的取数口，被删掉前端就整块空着。
    src = (ROOT / "autoloop" / "factory" / "web.py").read_text(encoding="utf-8")
    assert '@bp.get("/api/search")' in src
    assert "def api_search" in src
    page = (ROOT / "autoloop" / "templates" / "chat.html").read_text(encoding="utf-8")
    assert "/factory/api/search" in page     # 前端确实在调这个口
    assert "function srHl" in page and "<mark>$1</mark>" in page
    assert "sr-row" in page and "sr-hit" in page
