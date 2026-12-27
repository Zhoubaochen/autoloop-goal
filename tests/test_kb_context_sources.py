"""会话不进「参考来源」。

人问一句，检索把自己以前说过的话当成资料引回来（用词一样所以分数还很高）——
那不是证据，也没有信息量，正是「引用的东西是啥玩意」的来源。
"""

from __future__ import annotations

from autoloop.factory.kb import Knowledge
from autoloop.factory.knowledge.base import Hit


def _kb(tmp_path, monkeypatch, hits):
    kb = Knowledge(str(tmp_path))
    monkeypatch.setattr(kb, "_search",
                        lambda q, limit=5, pid="": {"hits": list(hits), "route": "t"})
    monkeypatch.setattr(kb, "_body", lambda h, n=0: "正文：%s" % h.title)
    return kb


def test_context_drops_session_hits(tmp_path, monkeypatch):
    hits = [
        Hit(id="chat:1", source="local", title="在项目根目录建个 notes 目录",
            snippet="同一个问题", score=0.98, meta={"kind": "chat"}),
        Hit(id="excel:1", source="excel", title="2026 周会待办 / 待办",
            snippet="张三 写周报", score=0.81, meta={"kind": "sheet"}),
    ]
    got = _kb(tmp_path, monkeypatch, hits).context("这张表里都有谁")
    assert "会话" not in got["block"]
    assert "在项目根目录建个 notes 目录" not in got["block"]
    assert [c["id"] for c in got["cards"]] == ["excel:1"]


def test_context_all_sessions_gives_nothing(tmp_path, monkeypatch):
    """只有会话命中，就当没检索到：交给 Agent 答，别拿自己的旧话当依据。

    也不能装作「查过了有依据」——没命中就要明说没找到，否则 Agent 会用
    自己的知识自信作答，读的人看不出这句没有出处。
    """
    hits = [Hit(id="chat:2", source="local", title="验收-后台回复",
                snippet="同一句", score=0.99, meta={"kind": "chat"})]
    got = _kb(tmp_path, monkeypatch, hits).context("如果只做一个你选哪个先")
    assert got["cards"] == []
    assert "验收-后台回复" not in got["block"]
    assert "没有找到" in got["block"]


def test_context_keeps_low_score_out(tmp_path, monkeypatch):
    hits = [Hit(id="wiki:p1", source="wiki", title="作废流程", snippet="epoch",
                score=0.31, meta={})]
    got = _kb(tmp_path, monkeypatch, hits).context("作废")
    assert got["cards"] == []
    assert "作废流程" not in got["block"]
