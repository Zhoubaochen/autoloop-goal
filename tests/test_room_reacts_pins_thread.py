"""频道里的三件小事：回应、串、置顶。

用户是先看了 UI 再拍「一起做」，所以这三样要一起落地，且都得扛住刷新：

1. 回应（看过 / 已办 / 想法）是同一个人一种表态只能算一次，再点就是撤掉；
2. 串是把一条讨论收回原消息下面，Agent 在那个串里回的话也得落回同一条串；
3. 置顶只记「哪条被谁钉的」，正文还在消息里，钉的时候连原文一起给页面。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from flask import Flask

from autoloop.factory.chats import ChatStore
from autoloop.factory.rooms import RoomRunner, RoomStore
from autoloop.factory.service import FactoryService
from autoloop.factory.web import bp

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    return tmp_path / "home"


def _app(tmp_path):
    app = Flask(__name__)
    app.register_blueprint(bp)
    app.extensions["factory_service"] = FactoryService(tmp_path / "f")
    app.extensions["factory_chats"] = ChatStore(tmp_path / "chat.sqlite3")
    return app


def _room(store: RoomStore, name: str = "产品需求") -> str:
    return store.create(name, "", by="小王")["id"]


# ---------------- 回应 ----------------

def test_react_toggles_and_counts(tmp_path):
    store = RoomStore(tmp_path / "rooms.sqlite3")
    rid = _room(store)
    m = store.append(rid, "user", "这版先别动登录", who="小王")

    rows = store.react(rid, m["id"], "小王", "eye")
    assert rows == [{"kind": "eye", "n": 1, "mine": True, "who": ["小王"]}]

    # 第二个人点同一个：一条胶囊两个数
    rows = store.react(rid, m["id"], "李雷", "eye")
    assert rows[0]["n"] == 2
    assert rows[0]["mine"] is True           # 返回的是「李雷自己」的视角
    assert store.reacts_of(rid, [m["id"]], "路人")[m["id"]][0]["mine"] is False

    # 同一个人再点一次 = 撤掉
    rows = store.react(rid, m["id"], "小王", "eye")
    assert rows[0]["n"] == 1
    assert rows[0]["who"] == ["李雷"]

    # 三种回应各算各的
    store.react(rid, m["id"], "小王", "done")
    kinds = {r["kind"]: r["n"] for r in store.reacts_of(rid, [m["id"]], "小王")[m["id"]]}
    assert kinds == {"done": 1, "eye": 1}


def test_reacts_of_only_this_page(tmp_path):
    store = RoomStore(tmp_path / "rooms.sqlite3")
    rid = _room(store)
    a = store.append(rid, "user", "一", who="小王")
    store.react(rid, a["id"], "小王", "idea")
    assert store.reacts_of(rid, [], "小王") == {}
    assert store.reacts_of(rid, [a["id"] + 99], "小王") == {}


def test_react_api(tmp_path, home):
    app = _app(tmp_path)
    with app.test_client() as c:
        rid = c.post("/factory/api/rooms", json={"name": "产品需求"}).get_json()["room"]["id"]
        mid = c.post(f"/factory/api/rooms/{rid}/messages",
                     json={"text": "这版先别动登录"}).get_json()["message"]["id"]
        d = c.post(f"/factory/api/rooms/{rid}/messages/{mid}/reacts",
                   json={"kind": "done"}).get_json()
        assert d["ok"] is True and d["reacts"][0]["kind"] == "done"
        # 没这条消息就不能凭空点
        assert c.post(f"/factory/api/rooms/{rid}/messages/9999/reacts",
                      json={"kind": "done"}).status_code == 404
        # 页面重开时，回应跟着消息一起回来
        payload = c.get(f"/factory/api/rooms/{rid}").get_json()
        assert payload["reacts"][str(mid)][0]["kind"] == "done"


# ---------------- 置顶 ----------------

def test_pins_carry_the_text(tmp_path):
    store = RoomStore(tmp_path / "rooms.sqlite3")
    rid = _room(store)
    m = store.append(rid, "bot", "只读账号的报错文案用「暂不支持修改」", who="Agent")
    store.pin(rid, m["id"], "小王")
    pins = store.pins(rid)
    assert len(pins) == 1
    assert pins[0]["content"].startswith("只读账号")
    assert pins[0]["by"] == "小王"
    # 同一条钉两次不会出现两条
    store.pin(rid, m["id"], "李雷")
    assert len(store.pins(rid)) == 1
    assert store.unpin(rid, m["id"]) is True
    assert store.pins(rid) == []
    assert store.unpin(rid, m["id"]) is False


def test_pin_api_and_delete_channel_cleans_up(tmp_path, home):
    app = _app(tmp_path)
    with app.test_client() as c:
        rid = c.post("/factory/api/rooms", json={"name": "产品需求"}).get_json()["room"]["id"]
        mid = c.post(f"/factory/api/rooms/{rid}/messages",
                     json={"text": "网关挡在 /api/write 前面"}).get_json()["message"]["id"]
        d = c.post(f"/factory/api/rooms/{rid}/pins", json={"mid": mid}).get_json()
        assert d["ok"] is True and len(d["pins"]) == 1
        assert c.post(f"/factory/api/rooms/{rid}/pins", json={"mid": 9999}).status_code == 404
        d2 = c.delete(f"/factory/api/rooms/{rid}/pins/{mid}").get_json()
        assert d2["ok"] is True and d2["pins"] == []
        # 删频道不能把置顶记录留成孤儿
        c.delete(f"/factory/api/rooms/{rid}")
        assert c.get("/factory/api/rooms").get_json()["rooms"] == []


# ---------------- 串 ----------------

def test_thread_is_stored_on_the_message(tmp_path, home):
    app = _app(tmp_path)
    with app.test_client() as c:
        rid = c.post("/factory/api/rooms", json={"name": "产品需求"}).get_json()["room"]["id"]
        root = c.post(f"/factory/api/rooms/{rid}/messages",
                      json={"text": "网关那块怎么挡"}).get_json()["message"]["id"]
        d = c.post(f"/factory/api/rooms/{rid}/messages",
                   json={"text": "批量改也要挡吧", "thread": root}).get_json()
        meta = json.loads(d["message"]["meta"])
        assert meta["thread"] == root
        # 不在这个频道里的消息号不能当串根
        d2 = c.post(f"/factory/api/rooms/{rid}/messages",
                    json={"text": "随便说一句", "thread": 999999}).get_json()
        assert "thread" not in str(d2["message"]["meta"])


def test_runner_reply_lands_in_the_same_thread(tmp_path):
    store = RoomStore(tmp_path / "rooms.sqlite3")
    rid = _room(store)
    root = store.append(rid, "user", "网关那块怎么挡", who="小王")
    child = store.append(rid, "user", "批量改也要挡吧", who="李雷",
                         meta=json.dumps({"thread": root["id"]}))
    runner = object.__new__(RoomRunner)
    runner.store = store
    meta = runner._thread_meta(rid, child["id"])
    assert json.loads(meta)["thread"] == root["id"]
    # 不在串里的消息，回答就正常落频道
    assert runner._thread_meta(rid, root["id"]) == ""


# ---------------- 页面上真的接上了 ----------------

def test_chat_page_wires_the_three(tmp_path):
    html = (ROOT / "autoloop" / "templates" / "chat.html").read_text(encoding="utf-8")
    # 回应 / 串 / 置顶的容器都在
    assert 'id="rmPins"' in html and 'id="rmThreadBar"' in html
    assert "data-rx=" in html and "data-pin=" in html and "data-thread=" in html
    # 串里的回复要能重排回根消息下面，而不是当成新消息排在末尾
    assert "function regroup" in html and "data-parent" in html
    # 发出去的消息带着串与回应
    assert "thread: th || null" in html
    assert "paints" not in html
    assert "'/reacts'" in html or "/reacts'" in html


def test_room_calls_go_through_the_factory_prefix(tmp_path):
    """频道接口都挂在 /factory 下。少写这个前缀会 404，而 404 在页面上表现为
    「点了没反应」——回应和置顶都踩过这个坑。"""
    html = (ROOT / "autoloop" / "templates" / "chat.html").read_text(encoding="utf-8")
    assert "'/api/rooms/" not in html and '"/api/rooms/' not in html
    for seg in ("/messages/", "/reacts", "/pins"):
        assert seg in html
    assert html.count("/factory/api/rooms/") >= 4
