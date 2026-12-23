"""待办源接「本地 Excel 连接器」：种类跟着连接器走、对象从目录里挑、列名自动读。

用户原话是「选不了表和字段啊，咋个用法」。所以这里锁住的是「不用手打 文件名::工作表名」：
1. 连接器得告诉页面自己认哪些种类（xlsx 只有「工作表」），页面别写死「数据表 / 页面」。
2. 对象列表由连接器给（chat-mentions），key 正好就是 rows() 要的那个串。
3. 对象选完就能读出列名，字段下拉才有东西可选。
4. 列不出来的时候要说清为什么（目录不存在 / 里面没表），不能拿「没填口令」糊过去。
"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest
from flask import Flask

from autoloop import connectors as conn
from autoloop.factory import web as webmod
from autoloop.factory.chats import ChatStore
from autoloop.factory.service import FactoryService
from autoloop.factory.web import bp


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    conn.clear_cache()
    return tmp_path / "home"


def _app(tmp_path):
    app = Flask(__name__)
    app.register_blueprint(bp)
    app.extensions["factory_service"] = FactoryService(tmp_path / "f")
    app.extensions["factory_chats"] = ChatStore(tmp_path / "chat.sqlite3")
    return app


def _csv(path: Path, header: list[str], rows: list[list[str]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)
    return path


def _xlsx_dir(tmp_path) -> Path:
    d = tmp_path / "报表"
    _csv(d / "本周待办.csv", ["标题", "日期", "备注", "完成"],
         [["写周报", "2026-12-24", "把坑写上", ""],
          ["对账", "2026-12-26", "", "已完成"]])
    return d


# ---------------- 页面拿得到「种类」 ----------------

def test_todo_sources_api_tells_page_the_kinds(tmp_path, home):
    """页面照 kinds 渲染「种类」下拉，别再写死数据表/页面。"""
    app = _app(tmp_path)
    conn.save_connector({"name": "本地Excel", "type": "xlsx", "baseUrl": str(_xlsx_dir(tmp_path))})

    with app.test_client() as c:
        d = c.get("/factory/api/todo-sources").get_json()
    assert d["ok"] is True
    assert len(d["connectors"]) == 1
    item = d["connectors"][0]
    assert item["type"] == "xlsx" and item["canRows"] is True
    assert item["kinds"] == [{"id": "s", "label": "工作表"}]


def test_template_builds_kind_and_object_from_connector(tmp_path):
    """模板里种类/对象是渲染出来的，不是死的两个 option。"""
    html = (Path(webmod.__file__).resolve().parent.parent / "templates" / "chat.html").read_text(
        encoding="utf-8")
    assert "function kindsOf(" in html
    assert "'<select id=\"srcKind\">'" in html or 'id="srcKind"' in html
    assert "kindsOf(cid)" in html
    # 对象要么给下拉（srcObjPick），要么给手填（srcObj），两者互斥
    assert "srcObjPick" in html and "__manual__" in html
    # 老的写死 option 不该再出现在待办源面板里
    assert '<option value="t">数据表' not in html
    assert '<option value="p">页面' not in html


# ---------------- 对象从连接器列出来 ----------------

def test_objects_are_listed_by_connector(tmp_path, home):
    app = _app(tmp_path)
    cid = conn.save_connector({"name": "本地Excel", "type": "xlsx",
                              "baseUrl": str(_xlsx_dir(tmp_path))})["id"]

    with app.test_client() as c:
        d = c.get(f"/factory/api/chat-mentions?connector={cid}&kind=s").get_json()

    assert d["ok"] is True and d["kind"] == "s"
    obj = d["objects"][0]
    assert obj["key"] == "本周待办.csv::Sheet1"
    assert obj["label"] == "本周待办.csv / Sheet1"


def test_picked_object_previews_columns(tmp_path, home):
    """选了对象就能读出列名——字段下拉才有内容，人不用再点一次「试读」才知道对不对。"""
    app = _app(tmp_path)
    cid = conn.save_connector({"name": "本地Excel", "type": "xlsx",
                              "baseUrl": str(_xlsx_dir(tmp_path))})["id"]

    with app.test_client() as c:
        objs = c.get(f"/factory/api/chat-mentions?connector={cid}&kind=s").get_json()["objects"]
        d = c.post("/factory/api/todo-sources/preview",
                   json={"connector": cid, "kind": "s", "object": objs[0]["key"]}).get_json()

    assert d["ok"] is True
    assert d["columns"] == ["标题", "日期", "备注", "完成"]
    assert d["rows"] == 2


# ---------------- 空列表得说清为什么 ----------------

def test_empty_folder_explains_itself(tmp_path, home):
    empty = tmp_path / "空目录"
    empty.mkdir()
    app = _app(tmp_path)
    cid = conn.save_connector({"name": "空Excel", "type": "xlsx", "baseUrl": str(empty)})["id"]

    with app.test_client() as c:
        d = c.get(f"/factory/api/chat-mentions?connector={cid}&kind=s").get_json()

    assert d["ok"] is True and d["objects"] == []
    assert "没有能读的表" in d["hint"]
    assert "口令" not in d["hint"], "本地目录不需要口令，别拿口令糊人"


def test_missing_folder_says_the_path(tmp_path, home):
    app = _app(tmp_path)
    gone = tmp_path / "早就删了"
    cid = conn.save_connector({"name": "坏路径", "type": "xlsx", "baseUrl": str(gone)})["id"]

    with app.test_client() as c:
        d = c.get(f"/factory/api/chat-mentions?connector={cid}&kind=s").get_json()

    assert d["objects"] == []
    assert "找不到这个目录" in d["hint"]
    assert "源站" not in d["hint"]


def test_typo_in_object_name_keeps_the_source_savable(tmp_path, home):
    """手填写错一个 sheet 名：试读要给人话，而不是 500。"""
    app = _app(tmp_path)
    cid = conn.save_connector({"name": "本地Excel", "type": "xlsx",
                              "baseUrl": str(_xlsx_dir(tmp_path))})["id"]

    with app.test_client() as c:
        r = c.post("/factory/api/todo-sources/preview",
                   json={"connector": cid, "kind": "s", "object": "本周待办.csv::没有这张表"})
    d = r.get_json()
    assert d["ok"] is False
    assert "Sheet1" in (d.get("message") or "") + (d.get("hint") or "")


# ---------------- 保存后能同步 ----------------

def test_saved_source_syncs_todos(tmp_path, home):
    app = _app(tmp_path)
    cid = conn.save_connector({"name": "本地Excel", "type": "xlsx",
                              "baseUrl": str(_xlsx_dir(tmp_path))})["id"]

    with app.test_client() as c:
        d = c.post("/factory/api/todo-sources", json={
            "label": "本周待办", "connector": cid, "kind": "s", "object": "本周待办.csv::Sheet1",
            "mapping": {"title": "标题", "date": "日期", "note": "备注", "done": "完成"}}).get_json()
        assert d["ok"] is True, d
        sid = d["source"]["id"]
        sync = c.post(f"/factory/api/todo-sources/{sid}/sync").get_json()
        assert sync["ok"] is True
        cal = c.get("/factory/api/calendar?start=2026-12-01&end=2026-12-31").get_json()

    titles = {i["title"]: i for i in cal["items"] if i["kind"] == "todo"}
    assert titles["写周报"]["date"] == "2026-12-24"
    assert titles["对账"]["status"] == "done"
