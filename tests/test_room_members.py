"""频道成员表：进过这个频道的人都在名单里，不只是说过话的。

用户原话：「你不列出来咋知道谁在频道里呢」——光靠 room_msgs 聚合答不了这个问题，
所以另存一张 room_members，打开频道就记一笔。

顺带锁住两件事：
- 队列条目要记「排给哪个 Agent」，一个频道里可能既有本机 Agent 也有别家机器挂进来的 bot；
- 镜像频道里也允许说话（贴到对面，署名是那个 bot），不再是只读。
"""

from __future__ import annotations

import json

from autoloop.factory.rooms import RoomStore


def _store(tmp_path) -> RoomStore:
    return RoomStore(tmp_path / "rooms.sqlite3")


def test_join_records_who_came_even_without_speaking(tmp_path):
    st = _store(tmp_path)
    rid = st.create("产品需求", by="小周")["id"]
    st.join(rid, "阿岚")
    st.join(rid, "老陈")

    names = [m["name"] for m in st.members(rid)]
    assert "阿岚" in names and "老陈" in names
    # 一个字都没说，但确实在名单里
    assert st.people(rid) == []


def test_join_twice_keeps_one_row_and_moves_to_front(tmp_path):
    st = _store(tmp_path)
    rid = st.create("产品需求")["id"]
    st.join(rid, "阿岚")
    st.join(rid, "老陈")
    st.join(rid, "阿岚")

    assert len(st.members(rid)) == 2
    assert [m["name"] for m in st.members(rid)][0] == "阿岚"


def test_members_are_per_room_and_dropped_with_the_room(tmp_path):
    st = _store(tmp_path)
    a = st.create("A")["id"]
    b = st.create("B")["id"]
    st.join(a, "阿岚")
    st.join(b, "老陈")
    assert [m["name"] for m in st.members(a)] == ["阿岚"]

    st.delete(a)
    with st._lock:  # noqa: SLF001 - 只是为了确认表里没留尾巴
        left = st._conn.execute(
            "SELECT COUNT(*) AS n FROM room_members WHERE room=?", (a,)).fetchone()
    assert int(left["n"]) == 0


def test_join_without_a_name_is_ignored(tmp_path):
    st = _store(tmp_path)
    rid = st.create("产品需求")["id"]
    assert st.join(rid, "  ") == {}
    assert st.members(rid) == []


def test_queue_remembers_which_agent_the_job_is_for(tmp_path):
    st = _store(tmp_path)
    local = st.create("产品需求")["id"]
    st.queue_add(local, 1, "小周", "看下接口", agent="Agent")
    assert [q["agent"] for q in st.queue_list(local)] == ["Agent"]


def test_queue_falls_back_to_room_agent_when_old_rows_have_none(tmp_path):
    st = _store(tmp_path)
    rid = st.create("产品需求")["id"]
    q = st.queue_add(rid, 1, "小周", "看下接口")   # 老调用没传 agent
    with st._lock:  # noqa: SLF001 - 模拟老库：那一列是空的
        st._conn.execute("UPDATE room_queue SET agent='' WHERE id=?", (int(q["id"]),))
        st._conn.commit()
    assert st.queue_list(rid)[0]["agent"] == "Agent"


def test_mirror_room_queue_is_labelled_with_the_far_bot(tmp_path):
    st = _store(tmp_path)
    room = st.link_remote("产品需求", "http://127.0.0.1:4200", "code1", "abc@bot",
                          remote_project="autoloop-goal")
    st.queue_add(room["id"], 0, "小周", "看下接口")
    assert st.queue_list(room["id"])[0]["agent"] == "abc@bot"
    assert room["remote_project"] == "autoloop-goal"
    assert st.agent_name(room["id"]) == "abc@bot"


def test_room_get_carries_members_and_join_api_adds_one(tmp_path, monkeypatch):
    import autoloop.factory.web as webmod
    from flask import Flask

    st = _store(tmp_path)
    rid = st.create("产品需求", by="小周")["id"]

    app = Flask(__name__)
    app.register_blueprint(webmod.bp)
    monkeypatch.setattr(webmod, "_rooms", lambda: st)
    monkeypatch.setattr(webmod, "_who", lambda: {"label": "阿岚", "role": "member"})

    client = app.test_client()
    assert json.loads(client.get(f"/factory/api/rooms/{rid}").data)["members"] == []

    body = json.loads(client.post(f"/factory/api/rooms/{rid}/join", json={}).data)
    assert body["ok"] is True
    assert [m["name"] for m in body["members"]] == ["阿岚"]

    again = json.loads(client.get(f"/factory/api/rooms/{rid}").data)
    assert [m["name"] for m in again["members"]] == ["阿岚"]


def test_say_remote_refuses_on_a_local_room(tmp_path, monkeypatch):
    """本机频道走普通 /messages，不该被这条路接走：口径错了就是两条消息。"""
    import autoloop.factory.web as webmod
    from flask import Flask

    st = _store(tmp_path)
    rid = st.create("产品需求", by="小周")["id"]

    app = Flask(__name__)
    app.register_blueprint(webmod.bp)
    monkeypatch.setattr(webmod, "_rooms", lambda: st)
    monkeypatch.setattr(webmod, "_who", lambda: {"label": "小周", "role": "owner"})

    res = app.test_client().post(f"/factory/api/rooms/{rid}/say-remote",
                                 json={"text": "在吗"})
    assert res.status_code == 400
    assert "not_federated" in res.data.decode()
