"""待办的起止时间（time + time_end）。

锁三件事：
1. `time_end` 落库、能读出来、日历条目里带 `timeEnd`（前端才画得出 09:30–11:00）。
2. 起止必须成对且方向正确：只有结束时间、结束 <= 开始、格式不对都报 `bad_time_end`。
3. 只改开始时间时，原有结束时间若被挤到前面，也要当场拦下来（不能留一段反向区间）。
"""

from __future__ import annotations

import json

import pytest

from autoloop.factory import calendar_view
from autoloop.factory import todos as todo_store


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    return tmp_path / "home"


def test_time_range_is_stored_and_listed(home):
    row = todo_store.add_todo({"title": "评审会", "date": "2026-12-24",
                               "time": "09:30", "time_end": "11:00"})
    assert row["time"] == "09:30" and row["time_end"] == "11:00"

    saved = json.loads((home / "todos.json").read_text(encoding="utf-8"))["todos"][0]
    assert saved["time"] == "09:30" and saved["time_end"] == "11:00"

    got = todo_store.get_todo(row["id"])
    assert got["time_end"] == "11:00"


def test_time_end_is_optional(home):
    row = todo_store.add_todo({"title": "交材料", "date": "2026-12-24", "time": "09:30"})
    assert row["time"] == "09:30" and row["time_end"] == ""

    # 完全没有时间的待办也允许
    plain = todo_store.add_todo({"title": "随手记", "date": "2026-12-24"})
    assert plain["time"] == "" and plain["time_end"] == ""


def test_time_end_rejects_bad_values(home):
    # 结束早于开始
    with pytest.raises(todo_store.TodoError) as exc:
        todo_store.add_todo({"title": "x", "date": "2026-12-24",
                             "time": "11:00", "time_end": "09:30"})
    assert exc.value.code == "bad_time_end"

    # 首尾相同也算错：这不是一段区间
    with pytest.raises(todo_store.TodoError) as exc:
        todo_store.add_todo({"title": "x", "date": "2026-12-24",
                             "time": "10:00", "time_end": "10:00"})
    assert exc.value.code == "bad_time_end"

    # 只有结束、没有开始
    with pytest.raises(todo_store.TodoError) as exc:
        todo_store.add_todo({"title": "x", "date": "2026-12-24", "time_end": "10:00"})
    assert exc.value.code == "bad_time_end"

    # 格式不对
    with pytest.raises(todo_store.TodoError) as exc:
        todo_store.add_todo({"title": "x", "date": "2026-12-24",
                             "time": "09:00", "time_end": "25:00"})
    assert exc.value.code == "bad_time_end"


def test_update_time_range(home):
    row = todo_store.add_todo({"title": "评审会", "date": "2026-12-24",
                               "time": "09:30", "time_end": "11:00"})

    got = todo_store.update_todo(row["id"], {"time_end": "12:00"})
    assert got["time_end"] == "12:00"

    # 只推后开始时间：结束时间也就顺势变得不合法，必须报出来
    with pytest.raises(todo_store.TodoError) as exc:
        todo_store.update_todo(row["id"], {"time": "13:00"})
    assert exc.value.code == "bad_time_end"

    # 两个一起改就没事
    got = todo_store.update_todo(row["id"], {"time": "13:00", "time_end": "14:30"})
    assert got["time"] == "13:00" and got["time_end"] == "14:30"

    # 清空结束时间：回到「只有开始」
    got = todo_store.update_todo(row["id"], {"time_end": ""})
    assert got["time"] == "13:00" and got["time_end"] == ""


def test_calendar_item_carries_time_end(home):
    todo_store.add_todo({"title": "评审会", "date": "2026-12-24",
                         "time": "09:30", "time_end": "11:00"})
    todo_store.add_todo({"title": "交材料", "date": "2026-12-24", "time": "15:00"})

    payload = calendar_view.range_items("2026-12-24", "2026-12-24")
    todos = {it["title"]: it for it in payload["items"] if it["kind"] == "todo"}
    assert todos["评审会"]["time"] == "09:30" and todos["评审会"]["timeEnd"] == "11:00"
    assert todos["交材料"]["timeEnd"] == ""


def test_source_sync_carries_time_end(home):
    stats = todo_store.upsert_external("wps", [
        {"ext_id": "r1", "title": "周会", "date": "2026-12-25",
         "time": "14:00", "time_end": "15:00"},
    ])
    assert stats["added"] == 1
    row = [r for r in todo_store.list_todos() if r.get("ext_id") == "r1"][0]
    assert row["time_end"] == "15:00"

    # 源里这一列没了：跟着清掉，别留半截旧区间
    todo_store.upsert_external("wps", [
        {"ext_id": "r1", "title": "周会", "date": "2026-12-25", "time": "14:00"},
    ])
    row = [r for r in todo_store.list_todos() if r.get("ext_id") == "r1"][0]
    assert row["time_end"] == ""

    # 源里给的结束时间早于开始：整条不同步，报错而不是悄悄改坏
    with pytest.raises(todo_store.TodoError) as exc:
        todo_store.upsert_external("wps", [
            {"ext_id": "r1", "title": "周会", "date": "2026-12-25",
             "time": "14:00", "time_end": "13:00"},
        ])
    assert exc.value.code == "bad_time_end"


def test_api_accepts_time_end(home, tmp_path):
    pytest.importorskip("flask")
    from flask import Flask

    from autoloop.factory import web as factory_web

    app = Flask(__name__)
    app.config["FACTORY_HOME"] = str(tmp_path / "factory")
    app.register_blueprint(factory_web.bp)
    c = app.test_client()

    r = c.post("/factory/api/todos", json={"title": "评审会", "date": "2026-12-24",
                                          "time": "09:30", "time_end": "11:00"})
    assert r.status_code == 201, r.get_data(as_text=True)
    assert r.get_json()["todo"]["time_end"] == "11:00"

    cal = c.get("/factory/api/calendar?start=2026-12-24&end=2026-12-24").get_json()
    item = [it for it in cal["items"] if it["kind"] == "todo"][0]
    assert item["timeEnd"] == "11:00"

    r = c.post("/factory/api/todos", json={"title": "反了", "date": "2026-12-24",
                                          "time": "11:00", "time_end": "09:30"})
    assert r.status_code == 400 and r.get_json()["error"] == "bad_time_end"
