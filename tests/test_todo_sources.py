"""外部待办源：把表格读成日历上的待办。

锁这几件事：
1. 日期/时间不管写成什么样都能认出来，认不出来的行跳过、不炸。
2. 列映射真的生效：标题、日期必填，时间/备注/完成可选。
3. 同步是「以表为准」：新增、改动、表里没了就删，本地 id 不变。
4. 配置非法时给一句人话，不是 500。
"""

from __future__ import annotations

import pytest

from autoloop.factory import todo_sources as src
from autoloop.factory import todos as todo_store


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    return tmp_path / "home"


def fake_table(monkeypatch, rows, columns=None):
    """假连接器：plugin_call('cid','rows',kind,key,limit) 直接回一张表。"""
    from autoloop import connectors as conn

    calls = []

    def _call(cid, name, *args, **kwargs):
        calls.append((cid, name) + tuple(args))
        assert name == "rows"
        return {"columns": columns or (list(rows[0]["cells"].keys()) if rows else []),
                "rows": rows, "source": "表1"}

    monkeypatch.setattr(conn, "plugin_call", _call)
    return calls


def cfg(**over):
    base = {"label": "周会待办", "connector": "c1", "kind": "t", "object": "表1",
            "mapping": {"title": "事项", "date": "截止", "time": "", "note": "备注", "done": "状态"}}
    base.update(over)
    return base


# ---------------- 日期/时间解析 ----------------

@pytest.mark.parametrize("text,want", [
    ("2026-12-22", "2026-12-22"),
    ("2026/12/22", "2026-12-22"),
    ("2026.12.22", "2026-12-22"),
    ("2026年12月22日", "2026-12-22"),
    ("20261222", "2026-12-22"),
    ("2026-12-22 09:30", "2026-12-22"),
    ("2026-12-22T09:30:00+08:00", "2026-12-22"),
    ("12-22", f"{__import__('datetime').date.today().year}-12-22"),
    ("", ""),
    ("下周三", ""),
    ("2026-02-30", ""),
])
def test_parse_day(text, want):
    assert src.parse_day(text) == want


@pytest.mark.parametrize("text,want", [
    ("2026-12-22 09:30", "09:30"),
    ("2026-12-22 9:5", "09:05"),
    ("2026-12-22 9：05", "09:05"),
    ("2026-12-22", ""),
    ("全天", ""),
    ("25:00", ""),
])
def test_parse_time(text, want):
    assert src.parse_time(text) == want


# ---------------- 配置校验 ----------------

def test_config_requires_connector_object_and_columns(home):
    with pytest.raises(src.SourceError) as e1:
        src.save_source({"object": "表1", "mapping": {"title": "事项", "date": "截止"}})
    assert e1.value.code == "source_need_connector"

    with pytest.raises(src.SourceError) as e2:
        src.save_source({"connector": "c1", "mapping": {"title": "事项", "date": "截止"}})
    assert e2.value.code == "source_need_object"

    with pytest.raises(src.SourceError) as e3:
        src.save_source({"connector": "c1", "object": "表1", "mapping": {"date": "截止"}})
    assert e3.value.code == "source_need_title"

    with pytest.raises(src.SourceError) as e4:
        src.save_source({"connector": "c1", "object": "表1", "mapping": {"title": "事项"}})
    assert e4.value.code == "source_need_date"


def test_save_list_and_delete(home):
    row = src.save_source(cfg())
    assert row["id"].startswith("ts_")
    assert row["label"] == "周会待办"
    assert row["doneValues"], "没填完成值就带一份默认的"
    assert [r["id"] for r in src.list_sources()] == [row["id"]]

    same = src.save_source({"object": "表2"}, row["id"])
    assert same["id"] == row["id"] and same["object"] == "表2"
    assert same["mapping"]["title"] == "事项", "局部更新不该把没传的映射清空"

    with pytest.raises(src.SourceError):
        src.save_source({"object": "x"}, "ts_nope")

    assert src.delete_source(row["id"])["removedTodos"] == 0
    assert src.list_sources() == []


# ---------------- 试读 ----------------

def test_preview_reports_columns_and_mapping(home, monkeypatch):
    fake_table(monkeypatch, [
        {"id": "r1", "cells": {"事项": "写复盘", "截止": "2026-12-22", "备注": "", "状态": ""}},
        {"id": "r2", "cells": {"事项": "交周报", "截止": "下周三", "备注": "", "状态": ""}},
    ])
    d = src.preview(cfg())
    assert d["columns"] == ["事项", "截止", "备注", "状态"]
    assert d["rows"] == 2
    assert d["mapped"] == 1 and d["skipped"] == 1
    assert d["sample"][0]["事项"] == "写复盘"


def test_preview_before_columns_are_picked(home, monkeypatch):
    """界面上第一次试读时还没有列可选：不能因为「标题列没选」就报错。"""
    fake_table(monkeypatch, [
        {"id": "r1", "cells": {"事项": "写复盘", "截止": "2026-12-22"}},
    ])
    d = src.preview({"connector": "c1", "object": "表1", "kind": "t"})
    assert d["columns"] == ["事项", "截止"]
    assert d["rows"] == 1
    assert d["mapped"] == 0          # 还没选列，不算跳过
    assert d["skipped"] == 0
    # 但保存仍然必须选完列
    with pytest.raises(src.SourceError) as e:
        src.save_source({"connector": "c1", "object": "表1"})
    assert e.value.code == "source_need_title"


def test_preview_carries_table_digest(home, monkeypatch):
    """页面上有多张表时，试读要把清单带回来，好让人知道该填 #几。"""
    from autoloop import connectors as conn

    monkeypatch.setattr(conn, "plugin_call", lambda *a, **k: {
        "columns": ["事项", "截止"],
        "rows": [{"id": "1-1", "cells": {"事项": "交周报", "截止": "2026-12-23"}}],
        "tables": [{"index": 1, "head": ["说明"], "rows": 1},
                   {"index": 2, "head": ["事项", "截止"], "rows": 1}]})
    d = src.preview(cfg())
    assert [t["index"] for t in d["tables"]] == [1, 2]
    assert d["tables"][1]["head"] == ["事项", "截止"]


# ---------------- 同步 ----------------

def test_sync_creates_updates_and_removes(home, monkeypatch):
    rows = [
        {"id": "r1", "cells": {"事项": "写复盘", "截止": "2026-12-22 09:30", "备注": "带数据", "状态": "未开始"}},
        {"id": "r2", "cells": {"事项": "交周报", "截止": "2026/12/23", "备注": "", "状态": "已完成"}},
    ]
    fake_table(monkeypatch, rows)
    s = src.save_source(cfg())
    res = src.sync(s["id"])
    assert (res["added"], res["updated"], res["removed"]) == (2, 0, 0)

    got = {t["ext_id"]: t for t in todo_store.list_todos()}
    assert got["r1"]["date"] == "2026-12-22" and got["r1"]["time"] == "09:30"
    assert got["r1"]["note"] == "带数据" and got["r1"]["done"] is False
    assert got["r2"]["done"] is True, "状态列命中完成值就该是已完成"
    first_id = got["r1"]["id"]
    assert all(t["source"] == s["id"] for t in got.values())

    # 表改了：r1 换日期、r2 删掉、r3 新增
    rows2 = [
        {"id": "r1", "cells": {"事项": "写复盘（改）", "截止": "2026-12-24", "备注": "", "状态": ""}},
        {"id": "r3", "cells": {"事项": "补测试", "截止": "12-25", "备注": "", "状态": ""}},
    ]
    fake_table(monkeypatch, rows2)
    res2 = src.sync(s["id"])
    assert (res2["added"], res2["updated"], res2["removed"]) == (1, 1, 1)

    got2 = {t["ext_id"]: t for t in todo_store.list_todos()}
    assert set(got2) == {"r1", "r3"}
    assert got2["r1"]["id"] == first_id, "本地 id 要稳定，会话里的引用才不断"
    assert got2["r1"]["title"] == "写复盘（改）" and got2["r1"]["date"] == "2026-12-24"
    assert got2["r3"]["date"].endswith("-12-25")


def test_sync_twice_is_idempotent(home, monkeypatch):
    fake_table(monkeypatch, [
        {"id": "r1", "cells": {"事项": "写复盘", "截止": "2026-12-22", "备注": "", "状态": ""}},
    ])
    s = src.save_source(cfg())
    src.sync(s["id"])
    res = src.sync(s["id"])
    assert (res["added"], res["updated"], res["unchanged"], res["removed"]) == (0, 0, 1, 0)
    assert len(todo_store.list_todos()) == 1


def test_manual_todos_are_untouched(home, monkeypatch):
    mine = todo_store.add_todo({"title": "自己记的", "date": "2026-12-22"})
    fake_table(monkeypatch, [
        {"id": "r1", "cells": {"事项": "写复盘", "截止": "2026-12-22", "备注": "", "状态": ""}},
    ])
    s = src.save_source(cfg())
    src.sync(s["id"])
    assert todo_store.get_todo(mine["id"]) is not None

    # 源里删空，只该清掉同步来的那条
    fake_table(monkeypatch, [])
    src.sync(s["id"])
    left = todo_store.list_todos()
    assert [t["id"] for t in left] == [mine["id"]]


def test_delete_source_drops_its_todos(home, monkeypatch):
    fake_table(monkeypatch, [
        {"id": "r1", "cells": {"事项": "写复盘", "截止": "2026-12-22", "备注": "", "状态": ""}},
    ])
    s = src.save_source(cfg())
    src.sync(s["id"])
    assert len(todo_store.list_todos()) == 1
    assert src.delete_source(s["id"])["removedTodos"] == 1
    assert todo_store.list_todos() == []


def test_column_name_drift_still_maps(home, monkeypatch):
    """表头多写两个字（「事项名称」）也别让人重配一遍。"""
    fake_table(monkeypatch, [
        {"id": "r1", "cells": {"事项名称": "写复盘", "截止日期": "2026-12-22", "备注": "", "状态": ""}},
    ])
    s = src.save_source(cfg())
    res = src.sync(s["id"])
    assert res["added"] == 1
    assert todo_store.list_todos()[0]["title"] == "写复盘"


def test_disabled_source_is_skipped(home, monkeypatch):
    fake_table(monkeypatch, [
        {"id": "r1", "cells": {"事项": "写复盘", "截止": "2026-12-22", "备注": "", "状态": ""}},
    ])
    s = src.save_source(cfg(enabled=False))
    with pytest.raises(src.SourceError) as exc:
        src.sync(s["id"])
    assert exc.value.code == "source_disabled"
    assert src.sync_all()["results"] == [], "停用的源不在「全部同步」里凑数"


def test_connector_error_is_passed_through(home, monkeypatch):
    from autoloop import connectors as conn

    def boom(cid, name, *args, **kwargs):
        raise conn.ConnectorError("connector_auth", "认证失败（HTTP 401）", "换个令牌", 401)

    monkeypatch.setattr(conn, "plugin_call", boom)
    s = src.save_source(cfg())
    with pytest.raises(src.SourceError) as exc:
        src.sync(s["id"])
    assert exc.value.code == "connector_auth" and exc.value.status == 401


def test_upsert_external_rejects_blank_source(home):
    with pytest.raises(todo_store.TodoError):
        todo_store.upsert_external("", [])
