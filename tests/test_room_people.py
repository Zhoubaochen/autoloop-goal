"""频道成员栏：这个频道里有谁，人跟 Agent 分开。

用户原话：「这个位置放频道成员吧，人和agent都要列出来，有图标标识出来哪些是agent」。
成员不是另存一张表，而是从 room_msgs 按发言聚合——删频道、删消息，名单自然跟着变。
"""

from __future__ import annotations

import json

from autoloop.factory.rooms import RoomStore


def _store(tmp_path) -> RoomStore:
    return RoomStore(tmp_path / "rooms.sqlite3")


def test_people_are_distinct_by_who_and_ordered_by_last_speech(tmp_path):
    st = _store(tmp_path)
    rid = st.create("产品需求", by="小周")["id"]
    st.append(rid, "user", "我先看接口", who="阿岚")
    st.append(rid, "user", "等他的字段", who="老陈")
    st.append(rid, "bot", "我看过了", who="Agent")
    st.append(rid, "user", "下午给结论", who="阿岚")

    people = st.people(rid)
    assert [p["name"] for p in people] == ["阿岚", "老陈"]  # 阿岚最后说话，排最前
    assert all(p["name"] != "Agent" for p in people)  # Agent 的回答不算人


def test_people_are_per_room(tmp_path):
    st = _store(tmp_path)
    a = st.create("A", by="小周")["id"]
    b = st.create("B", by="小周")["id"]
    st.append(a, "user", "A 里的话", who="阿岚")
    st.append(b, "user", "B 里的话", who="老陈")
    assert [p["name"] for p in st.people(a)] == ["阿岚"]
    assert [p["name"] for p in st.people(b)] == ["老陈"]


def test_people_skip_rows_without_a_name(tmp_path):
    st = _store(tmp_path)
    rid = st.create("产品需求")["id"]
    st.append(rid, "user", "没署名的老消息", who="")
    assert st.people(rid) == []


def test_api_room_get_carries_people_and_bots(tmp_path, monkeypatch):
    """页面靠 api_room_get 一次性拿到「人」和「bot」，右栏不用再单独问一次。"""
    import autoloop.factory.web as webmod

    st = _store(tmp_path)
    rid = st.create("产品需求", by="小周")["id"]
    st.append(rid, "user", "我先看接口", who="阿岚")

    from flask import Flask

    app = Flask(__name__)
    app.register_blueprint(webmod.bp)
    monkeypatch.setattr(webmod, "_rooms", lambda: st)
    monkeypatch.setattr(webmod, "_who", lambda: {"label": "小周", "role": "owner"})
    monkeypatch.setitem(app.extensions, "autoloop_rooms", st)

    res = app.test_client().get(f"/factory/api/rooms/{rid}")
    body = json.loads(res.data.decode())
    assert res.status_code == 200
    assert [p["name"] for p in body["people"]] == ["阿岚"]
    assert isinstance(body["bots"], list)
