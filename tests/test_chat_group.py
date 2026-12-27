"""会话像频道：不 @Agent 的话只是群聊。

两件事要钉住：
1. 一句没 @Agent 的话不能拉起 Agent，但必须落库——后面 @Agent 时它得在上下文里；
2. 一段会话里有两个人说话时，历史要带上「谁说的」，否则 Agent 会把别人说的
   当成提问那个人的意思接着往下答；一个人自己聊不标，免得句句挂名字。
"""

from __future__ import annotations

import pytest
from flask import Flask

from autoloop.factory import web as W
from autoloop.factory.chats import ChatStore


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(home))
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.register_blueprint(W.bp)
    return app.test_client(), ChatStore(home / "chat.sqlite3")


# ---------- 历史里认人 ----------
def test_history_keeps_single_speaker_clean(env):
    _, st = env
    chat = st.create()
    st.append(chat["id"], "user", "我先看下", by="小王")
    st.append(chat["id"], "bot", "好")
    hist = st.history(chat["id"], turns=5)
    assert [h["content"] for h in hist if h["role"] == "user"] == ["我先看下"], \
        "一个人自己聊，句首不该挂自己的名字"


def test_history_tags_who_when_two_people_talk(env):
    _, st = env
    chat = st.create()
    st.append(chat["id"], "user", "这单先挂起", by="小王")
    st.append(chat["id"], "user", "我来跟", by="小李")
    st.append(chat["id"], "bot", "收到")
    texts = [h["content"] for h in st.history(chat["id"], turns=5)]
    assert "小王：这单先挂起" in texts and "小李：我来跟" in texts
    assert "收到" in texts, "bot 的话不加前缀"


def test_history_untagged_when_speaker_unknown(env):
    _, st = env
    chat = st.create()
    st.append(chat["id"], "user", "没署名的一句")
    assert st.history(chat["id"], turns=5)[0]["content"] == "没署名的一句"


# ---------- 群聊接口 ----------
def test_group_message_is_stored_without_agent(env):
    client, st = env
    chat = st.create()
    r = client.post(f"/factory/api/chats/{chat['id']}/messages", json={"text": "这个我来跟"})
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    body = r.get_json()
    assert body["ok"] and body["id"]
    msgs = st.messages(chat["id"])
    assert [m["role"] for m in msgs] == ["user"], "群聊消息不该多出一条 bot 回复"
    assert msgs[0]["content"] == "这个我来跟"
    assert str(msgs[0].get("by") or ""), "得记下是谁说的"


def test_group_message_needs_content(env):
    client, st = env
    chat = st.create()
    r = client.post(f"/factory/api/chats/{chat['id']}/messages", json={"text": "  "})
    assert r.status_code == 400
    assert st.messages(chat["id"]) == []


def test_group_message_unknown_chat_is_404(env):
    client, _ = env
    r = client.post("/factory/api/chats/nope/messages", json={"text": "在吗"})
    assert r.status_code == 404


# ---------- 回答标「回的是谁、哪句」 ----------
def test_reply_meta_points_at_the_question(env):
    _, st = env
    chat = st.create()
    st.append(chat["id"], "user", "这单先挂起", by="小王")
    mid = st.append(chat["id"], "user", "我来跟这句", by="小李")["id"]
    r = W._reply_meta(st, chat["id"], mid)
    assert r["id"] == mid and r["by"] == "小李" and r["text"] == "我来跟这句"
    assert r["auto"] is True, "得跟人手引用的区分开"


def test_reply_meta_falls_back_to_last_human_line(env):
    _, st = env
    chat = st.create()
    st.append(chat["id"], "user", "第一句", by="小王")
    mid = st.append(chat["id"], "user", "最后一句", by="小李")["id"]
    # 没给 mid（编辑重发这类不重复落库的路径）：认最后一句人话
    r = W._reply_meta(st, chat["id"], 0)
    assert r["id"] == mid and r["text"] == "最后一句"


def test_reply_meta_uses_manual_quote(env):
    _, st = env
    chat = st.create()
    a = st.append(chat["id"], "user", "最早那句", by="小王")["id"]
    st.append(chat["id"], "user", "后来那句", by="小李")
    r = W._reply_meta(st, chat["id"], 0, {"id": a, "by": "小王", "text": "最早那句"})
    assert r["id"] == a and r["by"] == "小王"


def test_reply_meta_empty_when_nobody_asked(env):
    _, st = env
    chat = st.create()
    assert W._reply_meta(st, chat["id"], 0) is None
