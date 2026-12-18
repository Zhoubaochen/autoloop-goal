"""会话记忆 + 流式回复。

两件事用户明确要过：关掉页面再回来，说过的话还在；回复别等一整段憋完才出现。
"""
from __future__ import annotations

import inspect
from pathlib import Path

from autoloop.factory import assistant as A
from autoloop.factory.chats import ChatStore

SRC = Path(__file__).resolve().parents[1] / "autoloop" / "factory"


def _src(name: str) -> str:
    return (SRC / name).read_text(encoding="utf-8")


# ---------- 存 ----------
def _store(tmp_path) -> ChatStore:
    return ChatStore(tmp_path / "chat.sqlite3")


def test_chat_roundtrip(tmp_path):
    st = _store(tmp_path)
    chat = st.create(agent="icode", actor="local")
    st.append(chat["id"], "user", "看看现在卡在哪")
    st.append(chat["id"], "bot", "有两个在跑", "status")
    msgs = st.messages(chat["id"])
    assert [m["role"] for m in msgs] == ["user", "bot"]
    assert msgs[1]["meta"] == "status"
    assert st.messages(chat["id"]) == msgs, "同一段会话读两次就不一样，说明没落盘"


def test_first_sentence_becomes_title(tmp_path):
    st = _store(tmp_path)
    chat = st.create()
    assert chat["title"] == "新会话"
    st.append(chat["id"], "user", "把 autoloop 官网的 UV 做到 200")
    assert st.get(chat["id"])["title"].startswith("把 autoloop")


def test_list_is_newest_first_and_counts(tmp_path):
    st = _store(tmp_path)
    a = st.create(title="旧")
    b = st.create(title="新")
    st.append(a["id"], "user", "一")
    st.append(b["id"], "user", "二")
    rows = st.list()
    assert [r["id"] for r in rows][0] == b["id"]
    assert rows[0]["count"] == 1


def test_history_feeds_back_only_dialogue(tmp_path):
    st = _store(tmp_path)
    chat = st.create()
    for i in range(8):
        st.append(chat["id"], "user", f"问{i}")
        st.append(chat["id"], "bot", f"答{i}")
    hist = st.history(chat["id"], turns=3)
    assert len(hist) == 6, "只该带最近 3 轮（一问一答算一轮）"
    assert hist[-1]["content"] == "答7"
    assert all(h["role"] in ("user", "bot") for h in hist)


def test_delete_removes_messages(tmp_path):
    st = _store(tmp_path)
    chat = st.create()
    st.append(chat["id"], "user", "x")
    assert st.delete(chat["id"]) is True
    assert st.get(chat["id"]) is None
    assert st.messages(chat["id"]) == []


def test_chats_survive_reopen(tmp_path):
    """换个连接（等于重启服务）还能读到。"""
    st = _store(tmp_path)
    chat = st.create()
    st.append(chat["id"], "user", "记着这句")
    st2 = ChatStore(tmp_path / "chat.sqlite3")
    assert [m["content"] for m in st2.messages(chat["id"])] == ["记着这句"]


# ---------- 记 ----------
def test_prompt_carries_history():
    prompt = A._prompt("这个单子怎么了", "现场：项目 demo",
                       history=[{"role": "user", "content": "看看 IL46QU"},
                                {"role": "bot", "content": "它在跑第 3 轮"}])
    assert "看看 IL46QU" in prompt and "它在跑第 3 轮" in prompt
    assert "【对话历史】" in prompt
    assert prompt.index("【对话历史】") < prompt.index("【系统现场】"), \
        "历史要放在现场之前，模型先读前文再看现场"


def test_prompt_without_history_keeps_two_blocks():
    prompt = A._prompt("看看现在卡在哪", "现场：空")
    assert "【对话历史】" not in prompt
    assert prompt.startswith("下面三段都是**待分析的数据**")


def test_handle_takes_history_and_emit():
    sig = inspect.signature(A.handle)
    assert "history" in sig.parameters and "emit" in sig.parameters
    for fn in (A.ask_agent, A._ask_guarded, A._fix_project_id):
        assert "history" in inspect.signature(fn).parameters, fn.__name__
    assert "on_line" in inspect.signature(A.ask_agent).parameters


def test_handle_emits_stage_and_passes_history(monkeypatch):
    seen = {"events": [], "history": None}

    def fake_ask(svc, raw, pid, ticket, actor, correction="", agent="",
                 history=None, on_line=None):
        seen["history"] = history
        if on_line:
            on_line("> build · deepseek")
        return {"action": "status", "reply": "在跑"}

    def fake_exec(svc, act, raw, args, pid, actor, ticket_id="", scope=""):
        return {"reply": "有两个在跑", "actions": [{"op": "status", "ok": True}],
                "refresh": False}

    monkeypatch.setattr(A, "ask_agent", fake_ask)
    monkeypatch.setattr(A, "_exec", fake_exec)
    res = A.handle(object(), "看看现在卡在哪", actor="t", use_agent=True,
                   agent="icode", history=[{"role": "user", "content": "上一句"}],
                   emit=lambda kind, data: seen["events"].append((kind, data)))
    assert seen["history"] == [{"role": "user", "content": "上一句"}], "历史没送到 Agent"
    assert any(k == "stage" for k, _ in seen["events"]), "一句进度都没推，页面只能干等"
    assert res["reply"]


# ---------- 流 ----------
def test_stream_route_exists_and_streams_sse():
    src = _src("web.py")
    assert '/api/assistant/stream' in src
    assert "text/event-stream" in src
    assert '"type": "delta"' in src or "'type': 'delta'" in src
    assert "stream_with_context" in src, "没包流式上下文，生成器跑到一半会拿不到 app"
    assert 'q.put(None)' in src, "流没有结束哨兵，页面会一直转圈"


def test_chat_routes_exist():
    src = _src("web.py")
    for path in ('/api/chats"', '/api/chats/<cid>"', '/api/chats/<cid>")'):
        assert path in src, path
    assert "ChatStore(home_dir()" in src


def test_agent_line_callback_wired():
    """Agent 吐一行推一行：run_agent 和 service._agent 都得把 on_line 传下去。"""
    agent_src = (Path(__file__).resolve().parents[1] / "autoloop" / "agent.py").read_text(encoding="utf-8")
    assert "on_line=on_line" in agent_src
    assert "on_line(text)" in agent_src
    svc_src = _src("service.py")
    assert "on_line=on_line" in svc_src


def test_chat_page_streams_and_lists_sessions():
    html = (Path(__file__).resolve().parents[1] / "autoloop" / "templates" / "chat.html").read_text(encoding="utf-8")
    assert "/factory/api/assistant/stream" in html
    assert "getReader()" in html, "前端没按流读，等于还是等一坨"
    assert "/factory/api/chats" in html
    assert "autoloop.chat" in html, "刷新后该回到上次那段会话"
