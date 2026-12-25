"""会话不进检索榜单（只在「刚才那个」这类上下文追问里查）。

人问一句，索引里自己的旧话用词一模一样，覆盖率天然满分，直接把表格/文档挤下去——
这就是「净召回没用的会话」。所以在 SQL 层就排除，而不是取回 top-N 再过滤
（过滤只是把噪点删掉，真正该上的文档早被挤出榜单了）。
"""

from __future__ import annotations

from autoloop.factory.knowledge.index import LocalIndex

Q = "待办口径"


def _idx(tmp_path):
    idx = LocalIndex(str(tmp_path / "k.sqlite3"))
    idx.add(id="chat:1", kind="chat", title="2026 周会待办",
            body="待办口径 就是之前说过的那个：待办口径按未完成算", ts="2026-12-20")
    idx.add(id="fact:1", kind="fact", title="待办口径的维护规则",
            body="待办口径：只记未完成项，每行要有负责人和计划时间", ts="2026-12-19")
    idx.commit()
    return idx


def test_chat_hits_come_first_by_default(tmp_path):
    """前提先立住：不排除时会话确实排第一，否则这个修复测不出东西。"""
    hits = _idx(tmp_path).search(Q, limit=5)
    assert hits and hits[0].meta.get("kind") == "chat"


def test_exclude_chat_drops_sessions_entirely(tmp_path):
    hits = _idx(tmp_path).search(Q, limit=5, exclude_kinds=["chat"])
    assert [h.meta.get("kind") for h in hits] == ["fact"]


def test_context_route_still_sees_sessions(tmp_path):
    """上下文追问不该被这条规则挡住：kinds 白名单只放 chat 时照样取得到。"""
    hits = _idx(tmp_path).search(Q, limit=5, kinds=["chat", "memory"],
                                 exclude_kinds=None)
    assert [h.meta.get("kind") for h in hits] == ["chat"]
