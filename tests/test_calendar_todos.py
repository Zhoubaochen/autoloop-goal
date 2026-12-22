"""会话日历与个人待办。

锁四件事：
1. 待办存在数据目录的 todos.json 里，增删改都过一遍校验（日期/时间格式、空标题）。
2. 日历把目标截止、工单创建日、自动化的每次命中、待办摞到同一个日期轴上。
3. 接口能拿、能写、能删，坏日期给 400 而不是 500。
4. 会话里 @待办 能列出来，解析成标题 + 应用内链接（落回日历那天）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from autoloop.factory import calendar_view
from autoloop.factory import todos as todo_store


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    return tmp_path / "home"


# ---------------- 待办存储 ----------------

def test_todo_crud(home):
    row = todo_store.add_todo({"title": "写复盘", "date": "2026-12-22", "time": "09:30"})
    assert row["id"].startswith("td_")
    assert row["done"] is False

    rows = todo_store.list_todos()
    assert [r["title"] for r in rows] == ["写复盘"]
    assert json.loads((home / "todos.json").read_text(encoding="utf-8"))["todos"][0]["date"] == "2026-12-22"

    done = todo_store.update_todo(row["id"], {"done": True})
    assert done["done"] is True and done["done_at"]

    later = todo_store.add_todo({"title": "看板", "date": "2026-12-23", "time": "08:00"})
    assert [r["title"] for r in todo_store.list_todos("2026-12-23", "2026-12-23")] == ["看板"]

    assert todo_store.delete_todo(later["id"]) is True
    with pytest.raises(todo_store.TodoError) as exc:
        todo_store.delete_todo(later["id"])
    assert exc.value.code == "todo_missing"


def test_todo_rejects_bad_input(home):
    with pytest.raises(todo_store.TodoError) as exc:
        todo_store.add_todo({"title": "  ", "date": "2026-12-22"})
    assert exc.value.code == "title_empty"

    with pytest.raises(todo_store.TodoError) as exc:
        todo_store.add_todo({"title": "x", "date": "2026-13-40"})
    assert exc.value.code == "bad_date"

    with pytest.raises(todo_store.TodoError) as exc:
        todo_store.add_todo({"title": "x", "date": "2026-12-22", "time": "25:00"})
    assert exc.value.code == "bad_time"


def test_todo_survives_broken_file(home):
    (home / "todos.json").write_text("{ nope", encoding="utf-8")
    assert todo_store.list_todos() == []
    row = todo_store.add_todo({"title": "还能记", "date": "2026-12-22"})
    assert todo_store.get_todo(row["id"])["title"] == "还能记"


# ---------------- 日历聚合 ----------------

def test_calendar_merges_four_sources(home):
    todo_store.add_todo({"title": "写周报", "date": "2026-12-22", "time": "18:00"})
    (home / "rules.json").write_text(json.dumps({"rules": [
        {"name": "站会提醒", "when": {"cron": "30 9 * * *"}, "enabled": True},
        {"name": "停用的", "when": {"cron": "0 10 * * *"}, "enabled": False},
    ]}, ensure_ascii=False), encoding="utf-8")

    data = calendar_view.range_items("2026-12-21", "2026-12-23")
    kinds = {it["kind"] for it in data["items"]}
    assert "todo" in kinds and "cron" in kinds

    cron = [it for it in data["items"] if it["kind"] == "cron"]
    # 三天 × 每天一次命中，两个规则各算一条时间轴
    assert len(cron) == 6
    assert {it["time"] for it in cron} == {"09:30", "10:00"}
    stopped = [it for it in cron if it["title"] == "停用的"]
    assert stopped and all(it["status"] == "停用" for it in stopped)

    todo = [it for it in data["items"] if it["kind"] == "todo"][0]
    assert todo["date"] == "2026-12-22" and todo["time"] == "18:00"
    assert todo["url"].startswith("/factory/chat#tab=cal")


def test_calendar_puts_tickets_on_created_day(home):
    from autoloop.factory.store import FactoryStore

    store = FactoryStore(home / "factory")
    store.save_project({"id": "p1", "name": "演示项目"})
    store.save_ticket({"id": "t1", "project": "p1", "title": "修登录",
                       "created_at": "2026-12-22T10:00:00+08:00", "status": "queued"})

    items = calendar_view.range_items("2026-12-22", "2026-12-22")["items"]
    ticket = [it for it in items if it["kind"] == "ticket"][0]
    assert ticket["date"] == "2026-12-22"
    assert ticket["meta"] == "演示项目"
    assert ticket["url"] == "/factory/#/p/p1/t/t1"


def test_calendar_rejects_bad_range(home):
    with pytest.raises(ValueError):
        calendar_view.range_items("2026-12-22", "2026-12-01x")


def test_ticket_follows_plan_date(home):
    """排了计划日就按计划日上日历，没排才退回创建日。"""
    from autoloop.factory.store import FactoryStore

    store = FactoryStore(home / "factory")
    store.save_project({"id": "p1", "name": "演示项目"})
    store.save_ticket({"id": "t1", "project": "p1", "title": "有计划的",
                       "created_at": "2026-12-10T10:00:00+08:00", "status": "queued",
                       "planDate": "2026-12-22"})
    store.save_ticket({"id": "t2", "project": "p1", "title": "没计划的",
                       "created_at": "2026-12-10T11:00:00+08:00", "status": "queued"})

    on22 = [it for it in calendar_view.range_items("2026-12-22", "2026-12-22")["items"]
            if it["kind"] == "ticket"]
    assert [it["title"] for it in on22] == ["有计划的"]
    assert on22[0]["planned"] is True and on22[0]["pid"] == "p1"

    on10 = [it for it in calendar_view.range_items("2026-12-10", "2026-12-10")["items"]
            if it["kind"] == "ticket"]
    assert [(it["title"], it["planned"]) for it in on10] == [("没计划的", False)]


def test_update_ticket_plan_date(tmp_path):
    """计划日只能写成 YYYY-MM-DD；传空就清掉，日历退回创建日。"""
    from autoloop.factory.service import FactoryService

    svc = FactoryService(tmp_path / "f", agent_runner=lambda *a, **k: {"ok": True, "output": ""})
    svc.store.save_project({"id": "p1", "name": "演示项目", "repo": "", "baseBranch": "main"})
    svc.store.save_ticket({"id": "t1", "project": "p1", "title": "修登录", "brief": "",
                           "acceptance": [], "status": "ready_to_run", "attempt": 0,
                           "attempts": [], "created_at": "2026-12-10T10:00:00+08:00"})

    got = svc.update_ticket("p1", "t1", {"planDate": "2026-12-22"})
    assert got["planDate"] == "2026-12-22"

    with pytest.raises(Exception) as exc:
        svc.update_ticket("p1", "t1", {"planDate": "12/22/2026"})
    assert getattr(exc.value, "code", "") == "plan_date_invalid"

    got = svc.update_ticket("p1", "t1", {"planDate": ""})
    assert "planDate" not in got


# ---------------- 接口 ----------------

def _client(tmp_path):
    pytest.importorskip("flask")
    from flask import Flask

    from autoloop.factory import web as factory_web

    app = Flask(__name__)
    app.config["FACTORY_HOME"] = str(tmp_path / "factory")
    app.register_blueprint(factory_web.bp)
    return app.test_client()


def test_api_todos_and_calendar(home, tmp_path):
    c = _client(tmp_path)

    r = c.post("/factory/api/todos", json={"title": "对一下口径", "date": "2026-12-22", "time": "10:00"})
    assert r.status_code == 201, r.get_data(as_text=True)
    tid = r.get_json()["todo"]["id"]

    cal = c.get("/factory/api/calendar?start=2026-12-01&end=2026-12-31").get_json()
    assert cal["ok"] and cal["today"]
    assert [it["title"] for it in cal["items"] if it["kind"] == "todo"] == ["对一下口径"]

    r = c.patch("/factory/api/todos/" + tid, json={"done": True})
    assert r.status_code == 200 and r.get_json()["todo"]["done"] is True

    r = c.post("/factory/api/todos", json={"title": "x", "date": "12/22/2026"})
    assert r.status_code == 400 and r.get_json()["error"] == "bad_date"

    r = c.delete("/factory/api/todos/" + tid)
    assert r.status_code == 200 and r.get_json()["ok"] is True

    # 一次只让看两个月，跨季度的区间直接顶回去
    r = c.get("/factory/api/calendar?start=2026-12-01&end=2027-03-01")
    assert r.status_code == 400 and r.get_json()["error"] == "bad_range"


def test_mentions_list_and_resolve_todo(home, tmp_path):
    c = _client(tmp_path)
    row = c.post("/factory/api/todos", json={"title": "准备周会材料", "date": "2026-12-24"}).get_json()["todo"]

    data = c.get("/factory/api/chat-mentions").get_json()
    todos = {t["id"]: t for t in data["todos"]}
    assert todos[row["id"]]["label"] == "准备周会材料"
    assert todos[row["id"]]["desc"].startswith("2026-12-24")

    res = c.post("/factory/api/chat-mentions/resolve",
                 json={"refs": ["@待办:" + row["id"]]}).get_json()
    obj = res["objects"][0]
    assert obj["kind"] == "待办"
    assert obj["label"] == "准备周会材料"
    assert obj["url"].endswith("#tab=cal&date=2026-12-24&todo=" + row["id"])
