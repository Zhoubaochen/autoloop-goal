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


def test_todo_repeat_expands_in_calendar(home):
    """重复待办按区间摊开：id 不变，date 换成每次命中的那天，起点记在 baseDate。"""
    daily = todo_store.add_todo({"title": "站会", "date": "2026-12-01", "time": "09:30",
                                "repeat": "daily", "until": "2026-12-05"})
    weekly = todo_store.add_todo({"title": "周复盘", "date": "2026-12-01", "repeat": "weekly"})
    once = todo_store.add_todo({"title": "交材料", "date": "2026-12-03"})

    items = [it for it in calendar_view.range_items("2026-12-01", "2026-12-31")["items"]
             if it["kind"] == "todo"]
    by_title = {}
    for it in items:
        by_title.setdefault(it["title"], []).append(it)

    # 有 until：只到 5 号，六天里 5 天？1..5 共 5 天
    assert [it["date"] for it in by_title["站会"]] == \
        ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05"]
    assert {it["id"] for it in by_title["站会"]} == {daily["id"]}
    assert {it["baseDate"] for it in by_title["站会"]} == {"2026-12-01"}
    assert by_title["站会"][0]["repeat"] == "daily" and by_title["站会"][0]["repeatLabel"] == "每天"

    # 每周、没有 until：一整个 12 月落在 1/8/15/22/29
    assert [it["date"] for it in by_title["周复盘"]] == \
        ["2026-12-01", "2026-12-08", "2026-12-15", "2026-12-22", "2026-12-29"]
    assert by_title["周复盘"][0]["until"] == ""

    assert [it["date"] for it in by_title["交材料"]] == ["2026-12-03"]


def test_todo_repeat_edges(home):
    """跨月跳步、小月跳过、结束日早于起点报错、以及只能靠 update 改的事。"""
    # 每月 31 号：2 月没有 31 号就跳过那个月，不许退到 28 号
    monthly = todo_store.add_todo({"title": "月度结算", "date": "2027-01-31", "repeat": "monthly"})
    days = [d.isoformat() for d in todo_store._series_days(
        todo_store.get_todo(monthly["id"]),
        todo_store.datetime(2027, 1, 1).date(), todo_store.datetime(2027, 5, 31).date())]
    assert days == ["2027-01-31", "2027-03-31", "2027-05-31"]

    # 每天重复，区间只截一小段：不能从起点一天天爬到区间
    daily = todo_store.add_todo({"title": "喝水", "date": "2026-01-01", "repeat": "daily"})
    got = todo_store.expand("2026-12-01", "2026-12-03")
    assert [r["on"] for r in got if r["id"] == daily["id"]] == \
        ["2026-12-01", "2026-12-02", "2026-12-03"]

    # 结束日早于起点、重复值不认识：都当场报错
    with pytest.raises(todo_store.TodoError) as exc:
        todo_store.add_todo({"title": "x", "date": "2026-12-10", "until": "2026-12-01"})
    assert exc.value.code == "bad_until"
    with pytest.raises(todo_store.TodoError) as exc:
        todo_store.add_todo({"title": "x", "date": "2026-12-10", "repeat": "每小时"})
    assert exc.value.code == "bad_repeat"

    # 改起点后，老的结束日落到起点之前：改这个字段时就报错，别留一条永远看不见的
    fix = todo_store.add_todo({"title": "改期", "date": "2026-12-01", "repeat": "weekly",
                               "until": "2026-12-20"})
    todo_store.update_todo(fix["id"], {"date": "2026-12-10", "until": "2026-12-24"})
    assert todo_store.get_todo(fix["id"])["until"] == "2026-12-24"
    with pytest.raises(todo_store.TodoError) as exc:
        todo_store.update_todo(fix["id"], {"date": "2026-12-30"})
    assert exc.value.code == "bad_until"


def test_undo_restores_same_id(home):
    """删了再撤销：id、完成态都按原样回来，会话里的 @待办: 引用不会断。"""
    row = todo_store.add_todo({"title": "别丢我", "date": "2026-12-24", "time": "08:15",
                               "repeat": "weekly", "until": "2026-12-31"})
    todo_store.update_todo(row["id"], {"done": True})
    snapshot = todo_store.get_todo(row["id"])
    todo_store.delete_todo(row["id"])
    assert todo_store.get_todo(row["id"]) is None

    back = todo_store.add_todo({"id": snapshot["id"], "title": snapshot["title"],
                                "date": snapshot["date"], "time": snapshot["time"],
                                "repeat": snapshot["repeat"], "until": snapshot["until"],
                                "done": snapshot["done"]})
    assert back["id"] == row["id"] and back["done"] is True
    assert [r["id"] for r in todo_store._load()] == [row["id"]]

    # 想冒用已存在的 id 不被接受：另发一个新号
    dup = todo_store.add_todo({"id": row["id"], "title": "第二条", "date": "2026-12-25"})
    assert dup["id"] != row["id"]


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


# ---------------- 单次完成：重复待办只勾这一次 ----------------

def test_single_done_skips_one_occurrence(home):
    row = todo_store.add_todo({"title": "站会", "date": "2026-12-21", "repeat": "weekly"})
    items = todo_store.expand("2026-12-21", "2027-01-11")
    assert [x["on"] for x in items] == ["2026-12-21", "2026-12-28", "2027-01-04", "2027-01-11"]
    assert [x["skipped"] for x in items] == [False, False, False, False]

    done = todo_store.update_todo(row["id"], {"skip": ["2026-12-28"]})
    assert done["skip"] == ["2026-12-28"]
    assert done["done"] is False            # 整条还在，只是这一次勾掉了
    items = todo_store.expand("2026-12-21", "2027-01-11")
    # 勾掉的那天不消失，留着当「已做过」的痕迹
    assert [x["on"] for x in items] == ["2026-12-21", "2026-12-28", "2027-01-04", "2027-01-11"]
    assert [x["skipped"] for x in items] == [False, True, False, False]

    # 撤销：把这一天从 skip 里去掉
    todo_store.update_todo(row["id"], {"skip": []})
    assert [x["skipped"] for x in todo_store.expand("2026-12-21", "2027-01-11")] == [False] * 4


def test_single_done_not_counted_as_next(home):
    """勾掉这一次之后，「下一次」要往后顺延，不能又把今天算进来。"""
    row = todo_store.add_todo({"title": "站会", "date": "2026-12-21", "repeat": "weekly"})
    assert todo_store.next_occurrences(row, "2026-12-21", 2) == ["2026-12-21", "2026-12-28"]
    todo_store.update_todo(row["id"], {"skip": ["2026-12-21"]})
    assert todo_store.next_occurrences(todo_store.get_todo(row["id"]), "2026-12-21", 2) == ["2026-12-28", "2027-01-04"]


def test_single_done_rejects_bad_day(home):
    row = todo_store.add_todo({"title": "站会", "date": "2026-12-21", "repeat": "weekly"})
    with pytest.raises(todo_store.TodoError) as exc:
        todo_store.update_todo(row["id"], {"skip": ["2026-13-40"]})
    assert exc.value.code == "bad_date"
    with pytest.raises(todo_store.TodoError) as exc:
        todo_store.update_todo(row["id"], {"skip": "2026-12-28"})
    assert exc.value.code == "bad_skip"


def test_single_done_shows_in_calendar_items(home):
    row = todo_store.add_todo({"title": "复盘", "date": "2026-12-21", "repeat": "weekly"})
    todo_store.update_todo(row["id"], {"skip": ["2026-12-28"]})
    items = [it for it in calendar_view.range_items("2026-12-21", "2027-01-11")["items"]
             if it["kind"] == "todo"]
    assert [it["date"] for it in items] == ["2026-12-21", "2026-12-28", "2027-01-04", "2027-01-11"]
    # 勾掉的那天照样在格子里，只是画成划线：status=done、skipped=True
    assert [it["skipped"] for it in items] == [False, True, False, False]
    assert [it["status"] for it in items] == ["", "done", "", ""]
    assert items[0]["skip"] == ["2026-12-28"]


def test_old_rows_without_skip_still_load(home):
    """存量 todos.json 没有 skip 字段：照旧能读、照旧展开。"""
    (home / "todos.json").write_text(json.dumps({"todos": [
        {"id": "td_oldone01", "title": "老待办", "date": "2026-12-22", "repeat": "daily"}]}),
        encoding="utf-8")
    rows = todo_store.list_todos()
    assert rows[0]["skip"] == []
    assert len(todo_store.expand("2026-12-22", "2026-12-24")) == 3


# ---------------- 点一条就进到它自己的地方 ----------------

def test_cron_item_links_to_its_own_rule(home):
    """自动化点开要落在这条规则的详情上，不是停在规则列表。"""
    (home / "rules.json").write_text(json.dumps({"rules": [
        {"name": "站会提醒", "when": {"cron": "30 9 * * *"}, "enabled": True},
        {"name": "周报 汇总&归档", "when": {"cron": "0 18 * * 5"}, "enabled": True},
    ]}, ensure_ascii=False), encoding="utf-8")

    items = calendar_view.range_items("2026-12-21", "2026-12-27")["items"]
    cron = [it for it in items if it["kind"] == "cron"]
    assert cron
    urls = {it["title"]: it["url"] for it in cron}
    assert urls["站会提醒"] == "/?panel=rules&rule=%E7%AB%99%E4%BC%9A%E6%8F%90%E9%86%92"
    # 名字里有空格和 & 也要能带过去，靠的是 urlencode 而不是字符串拼
    assert " " not in urls["周报 汇总&归档"] and "&rule=" in urls["周报 汇总&归档"]
    assert urls["周报 汇总&归档"].count("&") == 1


def test_templates_wire_the_deep_links():
    """模板得真的接上这些链接：规则详情弹层、待办定位到当天那一条。"""
    root = Path(__file__).resolve().parent.parent
    index_html = (root / "autoloop" / "templates" / "index.html").read_text(encoding="utf-8")
    chat_html = (root / "autoloop" / "templates" / "chat.html").read_text(encoding="utf-8")
    assert "q.get('rule')" in index_html and "viewRule(rule)" in index_html
    assert "focusTodo" in chat_html


def test_automation_chip_leads_somewhere():
    """格子里只有一条自动化→点它进那条规则的详情；多条→进规则列表，不能点了没反应。"""
    root = Path(__file__).resolve().parent.parent
    chat_html = (root / "autoloop" / "templates" / "chat.html").read_text(encoding="utf-8")
    # 单条：走正常 chip，带 data-id，点击时按 kind+id 找到 url 跳转
    assert "if (crons.length === 1) {" in chat_html
    assert "body += chip(crons[0]);" in chat_html
    # 多条：聚合标签自己带一个去处（规则列表），并由点击处理兜底跳转
    assert 'class="ci k-cron agg" data-kind="cron" data-href=' in chat_html
    assert 'if (chipEl.dataset.href) window.location.href = chipEl.dataset.href;' in chat_html
    # 聚合标签要有可点的指针
    assert ".ci.k-goal,.ci.k-ticket,.ci.k-cron,.ci.agg{cursor:pointer}" in chat_html
