"""一次引用多句 / 只把选中的几发出去 / 续不上的原生会话自己重开。

三件事都是「一次面对多句」的场景，所以放一起：
- 引用：以前只能回一句，实际常常是「这几句一起看」；
- 摘录分享：整段分享会把整段对话都发出去，人只想让对方看结论那几条；
- 续会话：库里记着的原生 session 在 Agent 那边可能已经没了（重启、升级、清目录），
  这种错不该让人去改配置，丢掉 id 重跑一次就好，但必须在回复里说清楚。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from autoloop.factory import assistant as A
from autoloop.factory import session_state
from autoloop.factory import web as W
from autoloop.factory.chats import ChatStore

ROOT = Path(__file__).resolve().parents[1]
HTML = ROOT / "autoloop" / "templates" / "chat.html"
SHARE_TPL = ROOT / "autoloop" / "templates" / "share_chat.html"
WEB = ROOT / "autoloop" / "factory" / "web.py"


def _store(tmp_path) -> ChatStore:
    return ChatStore(tmp_path / "chat.sqlite3")


# ---------- 一次引用多条 ----------
def test_quotes_meta_keeps_order_and_dedups(tmp_path):
    st = _store(tmp_path)
    cid = st.create()["id"]
    m1 = st.append(cid, "user", "第一句")["id"]
    m2 = st.append(cid, "bot", "第二句")["id"]
    got = W._quotes_meta([{"id": m1}, {"id": m2}, {"id": m1}], st, cid)
    assert [g["id"] for g in got] == [m1, m2], "顺序要跟选的时候一致，重复的只留一条"
    # 前端可以不传文字：正文库里就有，别让它推导出一句空引用
    assert got[0]["text"] == "第一句"


def test_quotes_meta_accepts_single_object(tmp_path):
    st = _store(tmp_path)
    cid = st.create()["id"]
    m1 = st.append(cid, "user", "只有一句")["id"]
    got = W._quotes_meta({"id": m1}, st, cid)
    assert len(got) == 1 and got[0]["id"] == m1


def test_quotes_meta_caps_at_six(tmp_path):
    st = _store(tmp_path)
    cid = st.create()["id"]
    ids = [st.append(cid, "user", f"第{i}句")["id"] for i in range(9)]
    got = W._quotes_meta([{"id": i} for i in ids], st, cid)
    assert len(got) == 6, "一次引六条以上就不是「我说的是哪几句」了"


def test_quotes_meta_drops_id_from_other_chat(tmp_path):
    st = _store(tmp_path)
    mine = st.create()["id"]
    other = st.create()["id"]
    foreign = st.append(other, "user", "别人会话里的话")["id"]
    got = W._quotes_meta([{"id": foreign, "text": "别处的"}], st, mine)
    assert got and got[0]["id"] == 0, "不是我这段会话的消息，只能记文字，不能带 id"


def test_meta_with_single_quote_stays_compatible():
    one = [{"id": 1, "by": "我", "text": "一句"}]
    two = one + [{"id": 2, "by": "Agent", "text": "两句"}]
    assert '"quote"' in W._meta_with(None, one[0], one), "一条引用仍写 quote，老页面照旧读得懂"
    assert '"quotes"' in W._meta_with(None, two[0], two)


def test_prompt_carries_every_quote():
    src = WEB.read_text("utf-8")
    # 逐条拼成一行「（引用谁：哪句）」，再拼正文；不是只取第一条
    assert 'for q in quotes) + text' in src
    assert "quotes[0] if quotes else None" in src


# ---------- 只把选中的几条发出去 ----------
def test_share_slice_roundtrip(tmp_path):
    st = _store(tmp_path)
    cid = st.create(title="排查过程")["id"]
    m1 = st.append(cid, "user", "先看日志")["id"]
    m2 = st.append(cid, "bot", "日志里是 502")["id"]
    st.append(cid, "bot", "中间这一大段不用给别人看")
    made = st.share_slice(cid, [m2, m1, m2, -3, "x"], "slugm")
    assert made["ids"] == [m2, m1], "按选的时候的顺序，去重、忽略脏值"
    got = st.slice_by_slug("slugm")
    assert got == {"chat_id": cid, "ids": [m2, m1]}
    assert st.slice_by_slug("nope") == {"chat_id": "", "ids": []}


def test_share_slice_empty_selection(tmp_path):
    st = _store(tmp_path)
    cid = st.create()["id"]
    assert st.share_slice(cid, [], "s0")["count"] == 0
    assert st.slice_by_slug("s0") == {"chat_id": "", "ids": []}, "空选择不该留一条空链接"


def test_delete_chat_kills_slice(tmp_path):
    st = _store(tmp_path)
    cid = st.create()["id"]
    mid = st.append(cid, "user", "一句")["id"]
    st.share_slice(cid, [mid], "slugm")
    st.delete(cid)
    # 会话删了，摘录链接也得跟着失效，否则别人还能翻到内容
    assert st.slice_by_slug("slugm") == {"chat_id": "", "ids": []}


def test_slice_routes_exist():
    src = WEB.read_text("utf-8")
    assert '/api/chats/<cid>/share-slice' in src
    assert '@share_bp.get("/s/m/<slug>")' in src
    seg = src.split("def api_chat_share_slice")[1].split("@bp.post(\"/api/chats\")")[0]
    assert "_chat_visible(cid)" in seg, "不能凭 id 把别人的会话摘出去"
    page = src.split("def share_slice_page")[1].split("@bp.get(\"/api/projects")[0]
    assert "noindex" in page and "no-store" in page


def test_slice_page_says_it_is_an_excerpt():
    tpl = SHARE_TPL.read_text("utf-8")
    assert "chat.slice" in tpl and "摘录" in tpl
    assert "<textarea" not in tpl, "摘录页同样只读"


# ---------- 续不上的原生会话 ----------
@pytest.mark.parametrize("err", [
    "Session not found: ses_abc",
    "unknown session ses_abc",
    "会话不存在",
    "会话已失效",
])
def test_session_gone_recognised(err):
    assert A._session_gone(err)


@pytest.mark.parametrize("err", [
    "", "model unavailable", "auth failed: 401", "timeout after 300s",
])
def test_session_gone_ignores_other_errors(err):
    # 别的错重开一次也不会好，重开只是白烧一轮
    assert not A._session_gone(err)


def test_ask_agent_reopens_once_when_session_gone(monkeypatch):
    calls = []

    class Svc:
        agents: dict = {}
        agent_name = ""

        def _agent(self, shim, cwd, name, **kw):
            calls.append(kw.get("session_id"))
            if kw.get("session_id"):
                return {"ok": False, "error": "Session not found: ses_old", "output": ""}
            return {"ok": True, "output": '{"action": "status"}', "session": "ses_new"}

    monkeypatch.setattr(A, "_gather_ctx", lambda *a, **k: ("现场：空", {}))
    monkeypatch.setattr(A, "_context_tainted", lambda svc: False)
    session_state.reset("ses_old")
    res = A.ask_agent(Svc(), "接着刚才那句", session_id="ses_old")
    assert calls == ["ses_old", ""], "只带一次 session 重试，别连环重试"
    assert res.get("action") == "status"
    assert session_state.reopened() is True, "页面得知道这轮是重新载入的"
    assert session_state.current() == "ses_new", "重开后的新 id 要记住，下一句接着续"


def test_ask_agent_does_not_retry_other_errors(monkeypatch):
    calls = []

    class Svc:
        agents: dict = {}
        agent_name = ""

        def _agent(self, shim, cwd, name, **kw):
            calls.append(kw.get("session_id"))
            return {"ok": False, "error": "model unavailable", "output": ""}

    monkeypatch.setattr(A, "_gather_ctx", lambda *a, **k: ("现场：空", {}))
    monkeypatch.setattr(A, "_context_tainted", lambda svc: False)
    session_state.reset("ses_old")
    with pytest.raises(Exception) as ei:
        A.ask_agent(Svc(), "在吗", session_id="ses_old")
    assert "model unavailable" in str(ei.value)
    assert calls == ["ses_old"]
    assert session_state.reopened() is False


def test_reopened_flag_reset_each_turn():
    session_state.reset("s1")
    assert session_state.reopened() is False
    session_state.note_reopened()
    assert session_state.reopened() is True
    session_state.reset("s1")
    # 不清掉的话，之后每一轮都会莫名多一句「前文已重新载入」
    assert session_state.reopened() is False


def test_reply_mentions_reload():
    src = WEB.read_text("utf-8")
    assert "session_state.reopened()" in src
    assert "重新载入" in src


def test_regen_history_does_not_repeat_current_line():
    src = WEB.read_text("utf-8")
    seg = src.split("elif history and not echo:")[1][:800]
    assert "history = history[:-1]" in seg
    # 只在和这句完全一样时砍掉：人真连说两遍同一句不能误删
    assert "== \" \".join(text.split())" in seg or ".join(text.split())" in seg


# ---------- 前端 ----------
def test_frontend_supports_multi_select():
    html = HTML.read_text("utf-8")
    for token in ("id=\"selBtn\"", "id=\"selBar\"", "id=\"selQuote\"", "id=\"selShare\"",
                  "function setSelMode", "function selQuotes", ".ch-selmode"):
        assert token in html, token
    assert "/share-slice" in html
    # 一条引用是常态，多条才走 quotes（老接口照旧）
    assert "function setQuotes" in html and "QUOTE_MAX" in html


def test_frontend_clears_selection_on_chat_switch():
    html = HTML.read_text("utf-8")
    seg = html.split("function openChat")[1][:1200]
    assert "setQuotes([])" in seg and "setSelMode(false)" in seg
    seg2 = html.split("function newChat")[1][:900]
    assert "setSelMode(false)" in seg2
