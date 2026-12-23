"""连接器的「地址」到底填目录还是填具体文件，界面上必须说清楚。

用户原话是「xls 连接器到底是配目录还是具体表要说清楚啊，不然用户咋知道咋个逻辑」。
Excel 连接器的地址两种都能填，但读到的范围完全不同：

1. 填目录 → 目录里（含子目录，最多三层）所有表都能选；
2. 填单个文件 → 只有它的工作表能选。

所以这里锁三件事：插件把差别写成界面上能看到的 help / scope 文案；接口把 scope 传下去；
模板真的把它渲染出来（别只躺在 Python 里）。
"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest
from flask import Flask

from autoloop import connectors as conn
from autoloop.factory.chats import ChatStore
from autoloop.factory.service import FactoryService
from autoloop.factory.web import bp

ROOT = Path(__file__).resolve().parents[1]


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


def _dir(tmp_path) -> Path:
    d = tmp_path / "报表"
    _csv(d / "本周待办.csv", ["标题", "日期"], [["写周报", "2026-12-24"]])
    _csv(d / "2026" / "周报.csv", ["标题", "日期"], [["对账", "2026-12-26"]])
    return d


# ---------------- 连接器类型自带说明 ----------------

def test_xlsx_type_explains_dir_and_single_file():
    from connectors.xlsx import connector as xlsx

    field = xlsx.TYPE["fields"]["baseUrl"]
    assert field["label"] == "目录或单个文件"
    help_text = field["help"]
    # 两种填法都要说，还得说出后果（能不能看到别的表）
    assert "目录" in help_text and "单个文件" in help_text
    assert ".xlsx" in help_text and "相对路径" in help_text
    # 类型名不能再叫「Excel 目录」——那会让人以为只能填文件夹
    assert "目录" not in xlsx.TYPE["label"]


def test_scope_text_differs_for_dir_and_file(tmp_path, home):
    from connectors.xlsx import connector as xlsx

    d = _dir(tmp_path)
    cid = conn.save_connector({"name": "本地Excel", "type": "xlsx", "baseUrl": str(d)})["id"]

    text = conn.scope_desc(cid, "s")
    assert "目录" in text and "2 个表" in text and "每张工作表都能选" in text

    one = d / "本周待办.csv"
    cid2 = conn.save_connector({"name": "单个表", "type": "xlsx", "baseUrl": str(one)})["id"]
    text2 = conn.scope_desc(cid2, "s")
    assert "单个文件" in text2 and "本周待办.csv" in text2 and "看不到别的表" in text2
    assert xlsx.TYPE["auth"] == "none"


def test_scope_survives_broken_path(tmp_path, home):
    """地址写错时不要抛错把页面弄崩，说明范围这句话只是不出现。"""
    cid = conn.save_connector({"name": "坏路径", "type": "xlsx",
                               "baseUrl": str(tmp_path / "不存在")})["id"]
    assert conn.scope_desc(cid, "s") == ""


# ---------------- 接口把 scope 传给页面 ----------------

def test_chat_mentions_returns_scope(tmp_path, home):
    app = _app(tmp_path)
    d = _dir(tmp_path)
    cid = conn.save_connector({"name": "本地Excel", "type": "xlsx", "baseUrl": str(d)})["id"]

    with app.test_client() as c:
        payload = c.get(f"/factory/api/chat-mentions?connector={cid}&kind=s").get_json()
        assert payload["ok"] is True and payload["objects"]
        assert "目录" in payload["scope"]
        assert "2 个表" in payload["scope"]

        one = d / "本周待办.csv"
        cid2 = conn.save_connector({"name": "单个表", "type": "xlsx",
                                    "baseUrl": str(one)})["id"]
        payload2 = c.get(f"/factory/api/chat-mentions?connector={cid2}&kind=s").get_json()
        assert "单个文件" in payload2["scope"]
        # 单个文件只列它自己的表
        assert [o["label"].split(" / ")[0] for o in payload2["objects"]] == ["本周待办.csv"]


def test_connector_without_scope_fn_still_works(tmp_path, home):
    """没有 describe_scope 的插件（比如 SQLite）不该多出一句半截文案。"""
    db = tmp_path / "a.sqlite3"
    db.write_bytes(b"")
    cid = conn.save_connector({"name": "本地库", "type": "sqlite", "baseUrl": str(db)})["id"]
    assert conn.scope_desc(cid) == ""


# ---------------- 页面上真的显示 ----------------

def test_admin_form_renders_help_line():
    html = (ROOT / "autoloop" / "templates" / "admin.html").read_text(encoding="utf-8")
    assert 'id="connBaseHelp"' in html
    # 说明紧跟地址输入框，且由插件给的 help 驱动，不是写死的一行
    assert "connBaseHelp').textContent = help" in html
    assert "hidden = !help" in html


def test_todo_panel_renders_scope_line():
    html = (ROOT / "autoloop" / "templates" / "chat.html").read_text(encoding="utf-8")
    assert "objScope" in html and "d.scope" in html
    assert "src-scope" in html


def test_probe_says_which_mode(tmp_path, home):
    """探测结果得写「这是目录 / 这是单个文件」，不然用户还是不知道填的是什么。"""
    d = _dir(tmp_path)
    cid = conn.save_connector({"name": "本地Excel", "type": "xlsx", "baseUrl": str(d)})["id"]
    steps = conn.probe_connector(cid)["steps"]
    path_step = [s for s in steps if s["key"] == "path"][0]
    assert path_step["label"] == "路径"
    assert "目录" in path_step["detail"] and "三层" in path_step["detail"]

    one = d / "本周待办.csv"
    cid2 = conn.save_connector({"name": "单个表", "type": "xlsx", "baseUrl": str(one)})["id"]
    step2 = [s for s in conn.probe_connector(cid2)["steps"] if s["key"] == "path"][0]
    assert "单个文件" in step2["detail"]
