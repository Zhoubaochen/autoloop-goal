"""引用某条消息：会话和频道里都要能「接着那句话往下说」。

用户原话只有一句「会话和频道里加下支持引用某条消息」。这里锁五件事：

1. 落库的仍是用户原话，引用单独躺在消息 meta 里（刷新后还能原样贴出来）；
2. 前端传来的消息 id 如果是别的会话/频道里的，不许认（否则点过去跳到别人的消息上）；
3. 引用里只留画得出来的一小截，别把整段正文抄进 meta；
4. 频道里 @Agent 时，被引用的原文要一起带给它，不然「这个」指的是哪句它不知道；
5. 页面上真有这些按钮和那块引用条（别只躺在 Python 里）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from flask import Flask

from autoloop.factory.chats import ChatStore
from autoloop.factory.rooms import RoomRunner, RoomStore
from autoloop.factory.service import FactoryService
from autoloop.factory.web import _meta_with, _quote_meta, bp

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


# ---------------- 引用只留能画出来的那点东西 ----------------

def test_quote_is_cleaned_and_shortened():
    long_text = "  " + ("很长的一句话 " * 40) + " "
    q = _quote_meta({"id": 7, "by": " 小王 ", "text": long_text})
    assert q["id"] == 7
    assert q["by"] == "小王"
    assert len(q["text"]) <= 160
    # 连续换行/空格压成一个，画出来才是一行
    assert "\n" not in _quote_meta({"id": 1, "text": "a\n\nb"})["text"]


def test_quote_needs_text():
    assert _quote_meta(None) is None
    assert _quote_meta({}) is None
    assert _quote_meta({"id": 3}) is None
    assert _quote_meta({"text": "   "}) is None
    assert _quote_meta("就是一句字符串") is None


def test_quote_from_another_chat_loses_the_id():
    """别处会话的消息编号不能认：文字留下，id 归零，页面就不会跳错地方。"""
    class Store:
        def message(self, cid, mid):
            return None          # 这段会话里没有这条

    q = _quote_meta({"id": 999, "by": "小王", "text": "那句"}, Store(), "别的会话")
    assert q["id"] == 0 and q["text"] == "那句"


def test_meta_keeps_images_and_quote_together():
    meta = json.loads(_meta_with([{"url": "/a.png", "name": "a.png"}],
                                 {"id": 2, "by": "Agent", "text": "好的"}))
    assert meta["images"][0]["url"] == "/a.png"
    assert meta["quote"]["id"] == 2
    # 都没有时不要写一个空 JSON 进库
    assert _meta_with() == ""
    assert _meta_with(None, None) == ""


# ---------------- 频道：存下来、读回来、带给 Agent ----------------

def test_room_message_stores_quote_in_meta(tmp_path, home):
    app = _app(tmp_path)
    with app.test_client() as c:
        rid = c.post("/factory/api/rooms", json={"name": "产品需求"}).get_json()["room"]["id"]
        first = c.post(f"/factory/api/rooms/{rid}/messages", json={"text": "这版先别动登录"}).get_json()
        assert first["ok"] is True
        mid = first["message"]["id"]

        second = c.post(f"/factory/api/rooms/{rid}/messages",
                        json={"text": "那这块怎么改？",
                              "quote": {"id": mid, "by": "小王", "text": "这版先别动登录"}})
        msg = second.get_json()["message"]
        # 落库的仍是原话，引用不粘进正文
        assert msg["content"] == "那这块怎么改？"
        meta = json.loads(msg["meta"])
        assert meta["quote"]["id"] == mid
        assert meta["quote"]["text"] == "这版先别动登录"


def test_room_quote_of_reads_back(tmp_path):
    store = RoomStore(tmp_path / "rooms.sqlite3")
    room = store.create("频道", "", by="小王")
    rid = room["id"]
    m = store.append(rid, "user", "这版先别动登录", who="小王",
                     meta=_meta_with(None, {"id": 0, "by": "小王", "text": "这版先别动登录"}))
    # 不启动线程，只要读消息这一半
    runner = object.__new__(RoomRunner)
    runner.store = store
    q = runner._quote_of(rid, int(m["id"]))
    assert q and q["text"] == "这版先别动登录"
    # 没有引用的消息读出来是 None，不能抛
    plain = store.append(rid, "user", "随便说一句", who="小王")
    assert runner._quote_of(rid, int(plain["id"])) is None
    # 不存在的消息也一样
    assert runner._quote_of(rid, 999999) is None


def test_room_prompt_carries_the_quoted_line():
    """@Agent 时把被引用的原文拼在提示词前面——落库的仍是用户那句。"""
    src = (ROOT / "autoloop" / "factory" / "rooms.py").read_text(encoding="utf-8")
    assert "_quote_of" in src
    assert "（引用" in src
    # 别再退回只传 text 的老写法
    assert "handle(svc, ask," in src
    assert "handle(svc, text," not in src


# ---------------- 页面上真的有入口 ----------------

def test_chat_page_has_quote_ui():
    html = (ROOT / "autoloop" / "templates" / "chat.html").read_text(encoding="utf-8")
    # 会话：输入框上方的引用条 + 消息里那块可点的引用
    assert 'id="quoteBar"' in html and 'id="rmQuoteBar"' in html
    assert "ch-quote-bar" in html and ".ch-quote{" in html.replace(".m ", ".m ")
    assert "data-quote" in html
    assert "data-jump" in html
    # 引用按钮跟复制/重新生成排在同一排操作图标里
    assert "actBtn('quote'" in html
    assert "quote: quote || null" in html and "quote: q || null" in html


def test_chat_page_renders_saved_quote_on_reload():
    """刷新后引用块要能重新画出来：meta 里那个 quote 得被解析。"""
    html = (ROOT / "autoloop" / "templates" / "chat.html").read_text(encoding="utf-8")
    assert "quote: o.quote && o.quote.text ? o.quote : null" in html
    assert "quoteBlock(pm.quote)" in html
    assert "metaQuote(m)" in html and "quoteHtml(" in html
