"""会话里用一句话记待办、勾掉、删掉。

锁三件事：
1. when.parse 认得出「明天下午三点」「每周三」「到 1 月 31 号」这些口头说法。
2. handle 走关键词通道也能记待办、列待办、勾掉、删掉（不依赖 Agent，不联网）。
3. 待办动作不会把「删工单」「查进度」这些老句子抢走。
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from autoloop.factory import assistant as A
from autoloop.factory import todos as todo_store
from autoloop.factory import when
from autoloop.factory.service import FactoryError, FactoryService


@pytest.fixture()
def svc(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    A._PENDING.clear()
    return FactoryService(tmp_path / "f")


TODAY = date(2026, 12, 22)


# ---------------- 时间解析 ----------------

@pytest.mark.parametrize("text,want", [
    ("记个待办：12 月 26 号下午三点交周报",
     {"date": "2026-12-26", "time": "15:00", "repeat": "none", "title": "交周报"}),
    ("明天早上八点半 交日报",
     {"date": "2026-12-23", "time": "08:30", "title": "交日报"}),
    ("每周三晚上8点 复盘",
     {"date": "2026-12-23", "time": "20:00", "repeat": "weekly", "title": "复盘"}),
    ("每两周周一 10:00 站会，到 1 月 31 号",
     {"date": "2026-12-28", "time": "10:00", "repeat": "biweekly",
      "until": "2027-01-31", "title": "站会"}),
    ("月底交税", {"date": "2026-12-31", "title": "交税"}),
    ("2027-01-08 15:30 体检",
     {"date": "2027-01-08", "time": "15:30", "title": "体检"}),
    ("26 号 交材料", {"date": "2026-12-26", "title": "交材料"}),
    ("记一条：买咖啡豆", {"date": "2026-12-22", "title": "买咖啡豆"}),
])
def test_when_parse(text, want):
    got = when.parse(text, TODAY)
    for key, val in want.items():
        assert got[key] == val, (key, got)


def test_when_parse_without_time_keeps_title():
    got = when.parse("把周报模板改好发给组里", TODAY)
    assert got["title"] == "把周报模板改好发给组里"
    assert got["time"] == "" and got["date"] == TODAY.isoformat()


# ---------------- 动作识别 ----------------

@pytest.mark.parametrize("text,act", [
    ("记个待办：明天下午三点交周报", "todo_add"),
    ("提醒我周五交周报", "todo_add"),
    ("我的待办还有哪些", "todo_list"),
    ("把交周报那条待办完成", "todo_done"),
    ("勾掉待办 交周报", "todo_done"),
    ("删掉交周报那条待办", "todo_del"),
    # 老的句子别被抢走
    ("把 t_100 这单删了", "delete"),
    ("现在有哪些在跑", "status"),
    ("建个工单，要求能选时间范围", "create"),
])
def test_detect(text, act):
    assert A.detect(text) == act


# ---------------- 会话里真的动手 ----------------

def test_chat_add_todo(svc, monkeypatch):
    res = A.handle(svc, "记个待办：2026年12月26号下午三点交周报")
    assert "交周报" in res["reply"] and "2026-12-26" in res["reply"]
    assert res["refresh"] is True
    rows = todo_store.list_todos()
    assert len(rows) == 1
    assert rows[0]["title"] == "交周报"
    assert rows[0]["date"] == "2026-12-26" and rows[0]["time"] == "15:00"
    assert json.loads(todo_store.path().read_text(encoding="utf-8"))["todos"][0]["id"] == rows[0]["id"]


def test_chat_add_repeat_todo_lands_on_calendar(svc):
    A.handle(svc, "记个待办：每周一上午十点站会，到 2027 年 1 月 25 号")
    row = todo_store.list_todos()[0]
    assert row["repeat"] == "weekly" and row["until"] == "2027-01-25"
    # 起点是「下一个周一」：这周四说「每周一」，第一次就是下周一
    got = todo_store.expand("2026-12-21", "2027-02-01")
    assert [x["on"] for x in got] == [row["date"], "2027-01-04", "2027-01-11",
                                     "2027-01-18", "2027-01-25"]
    assert all(x["repeat"] == "weekly" for x in got)


def test_chat_list_done_del(svc):
    A.handle(svc, "记个待办：2026年12月26号交周报")
    A.handle(svc, "记个待办：2026年12月30号体检")
    listed = A.handle(svc, "我的待办")
    assert "交周报" in listed["reply"] and "体检" in listed["reply"]

    A.handle(svc, "把交周报那条待办完成")
    assert [r["title"] for r in todo_store.list_todos() if r["done"]] == ["交周报"]

    A.handle(svc, "删掉体检那条待办")
    assert [r["title"] for r in todo_store.list_todos()] == ["交周报"]


def test_chat_add_without_title_asks(svc):
    with pytest.raises(FactoryError) as exc:
        A.handle(svc, "记个待办")
    assert exc.value.code == "todo_title_empty"
    assert todo_store.list_todos() == []


def test_chat_del_missing_says_so(svc):
    with pytest.raises(FactoryError) as exc:
        A.handle(svc, "把体检那条待办删了")
    assert exc.value.code == "todo_missing"


def test_todo_acts_skip_the_agent(svc, monkeypatch):
    """待办不等 Agent：Agent 卡住/超时不该让「记个待办」跟着卡。"""

    def _boom(*a, **k):
        raise AssertionError("待办不该走 Agent")

    monkeypatch.setattr(A, "_ask_guarded", _boom)
    res = A.handle(svc, "记个待办：2026年12月26号交周报", use_agent=True, agent="opencode")
    assert "交周报" in res["reply"]
    assert todo_store.list_todos()[0]["title"] == "交周报"


@pytest.mark.parametrize("text", [
    "你好，你能帮我记待办吗",
    "你会记待办吗？",
    "能不能帮我记个待办呢",
])
def test_question_about_todo_is_not_a_todo(svc, text):
    """问「能不能记待办」不是要记一条叫这句话的待办。"""
    res = A.handle(svc, text)
    assert todo_store.list_todos() == []
    assert "记个待办" in res["reply"]


def test_chat_done_repeat_only_this_time(svc):
    """会话里勾掉一条重复待办，只该勾掉这一次，系列还在。"""
    A.handle(svc, "记个待办：每天上午九点站会")
    row = todo_store.list_todos()[0]
    assert row["repeat"] == "daily"

    res = A.handle(svc, "把站会那条待办完成")
    assert "这一次" in res["reply"]
    row = todo_store.list_todos()[0]
    assert row["done"] is False and row["skip"] == [row["date"]]
    # 今天这次留着划线痕迹，明天那次照旧
    today = [x for x in todo_store.expand(row["date"], row["date"]) if x["on"] == row["date"]]
    assert len(today) == 1 and today[0]["skipped"] is True

    # 再来一次：勾的是下一次
    res = A.handle(svc, "把站会那条待办完成")
    assert "这一次" in res["reply"]
    assert len(todo_store.list_todos()[0]["skip"]) == 2
