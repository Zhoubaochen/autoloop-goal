"""@Agent 是「叫谁动手」，不是被操作的对象。

出过的错：会话里打「@Agent 帮我……」，后端从人话里挑「提到但不是 id 的名字」去猜项目，
把 Agent 当成了项目名，回一句「没找到叫「Agent」的项目」。这里锁住三件事：
1. 认动作的「人话」里没有 @Agent 这类触发词；
2. 只有 @Agent 不算带引用（否则会被当成「这句话在指某个对象」而不走关键词通道）；
3. 猜项目名时，@张三 / @icode 这些被喊的人不会被当成对象名。
"""

from __future__ import annotations

import pytest

from autoloop.factory import assistant as A
from autoloop.factory.service import FactoryError, FactoryService


@pytest.fixture()
def svc(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    A._PENDING.clear()
    return FactoryService(tmp_path / "f")


def test_agent_trigger_not_in_plain_text():
    for text in ("@Agent 帮我看看进度", "@助手 看下这单卡在哪", "@机器人 跑一轮",
                 "@AGENT 同步一下 gitee 的 issue"):
        plain = A._plain(text)
        assert "agent" not in plain.lower(), plain
        assert "助手" not in plain and "机器人" not in plain, plain
    assert A._plain("@Agent 帮我看看进度") == "帮我看看进度"


def test_agent_trigger_alone_is_not_a_reference():
    assert A.has_ref("@Agent 记个待办：明天下午三点交周报") is False
    assert A.has_ref("@助手 我的待办还有哪些") is False
    # 真引用照旧算引用
    assert A.has_ref("@xls:s:a.xlsx::sheet 有啥内容") is True


def test_agent_trigger_does_not_become_project_name(svc, monkeypatch):
    monkeypatch.setattr(svc, "list_projects",
                        lambda: [{"id": "export01", "name": "导出功能"},
                                 {"id": "report01", "name": "报表中心"}])
    # 两个项目、没指定 pid、句子里也没提项目：该问「要动哪个项目」，而不是说「没找到叫 Agent 的项目」
    with pytest.raises(FactoryError) as ei:
        A._find_project(svc, "", "@Agent 把这单跑一轮")
    assert ei.value.code == "project_ambiguous"
    assert "Agent" not in (ei.value.message or "")
    # 句子里确实提了真项目 id：照常认得
    assert A._find_project(svc, "", "@Agent 把 export01 这单跑一轮") == "export01"


def test_mentioned_person_is_not_project_name(svc, monkeypatch):
    monkeypatch.setattr(svc, "list_projects",
                        lambda: [{"id": "export01", "name": "导出功能"},
                                 {"id": "report01", "name": "报表中心"}])
    with pytest.raises(FactoryError) as ei:
        A._find_project(svc, "", "@张三 帮我看下这单卡在哪")
    assert "张三" not in (ei.value.message or "")
    # 自己打出来的英文名字还是要如实回「没有这个项目」
    with pytest.raises(FactoryError) as ei2:
        A._find_project(svc, "", "把 shopweb 这单跑一轮")
    assert ei2.value.code == "project_not_found" and "shopweb" in ei2.value.message


def test_agent_trigger_glued_to_chinese(svc):
    """「@Agent帮我看看」不打空格也要算叫 Agent，且不把 Agent 当对象名。"""
    assert A._plain("@Agent帮我看看这单") == "帮我看看这单"
    assert A._plain("@助手记个待办：明天下午三点交周报") == "记个待办：明天下午三点交周报"
    # 英文 agent 名要整词算：@agentic 是另一个触发词，别把 @agent 剥掉半截
    assert A._plain("@agentic 模式") == "模式"


def test_bare_agent_call_does_not_start_agent(svc):
    """只喊了一声 @Agent、没说做什么：问一句要干什么，别真起一个 agent 进程。"""
    res = A.handle(svc, "@Agent")
    assert res.get("_via") == "agent_noop"
    assert "在 @Agent 后面接着说事" in res["reply"]
