"""会话编辑：一键复制前端要有按钮，后端要能改一句话、从某处往后截断。"""
from __future__ import annotations

from pathlib import Path

from autoloop.factory.chats import ChatStore

TPL = Path(__file__).resolve().parents[1] / "autoloop" / "templates"
SRC = Path(__file__).resolve().parents[1] / "autoloop" / "factory"


# ---------- 存储层 ----------
def _store(tmp_path) -> ChatStore:
    st = ChatStore(tmp_path / "chat.sqlite3")
    return st


def _seed(st: ChatStore) -> tuple[str, list[dict]]:
    cid = st.create(title="t")["id"]
    a = st.append(cid, "user", "第一句")
    b = st.append(cid, "bot", "回答一")
    c = st.append(cid, "user", "第二句")
    d = st.append(cid, "bot", "回答二")
    return cid, [a, b, c, d]


def test_update_message_replaces_content(tmp_path):
    st = _store(tmp_path)
    cid, msgs = _seed(st)
    row = st.update_message(cid, msgs[0]["id"], "改过的第一句")
    assert row and row["content"] == "改过的第一句"
    assert [m["content"] for m in st.messages(cid)][0] == "改过的第一句"
    # 别的消息不能跟着变
    assert st.messages(cid)[1]["content"] == "回答一"


def test_update_message_rejects_other_chat(tmp_path):
    st = _store(tmp_path)
    cid, msgs = _seed(st)
    other = st.create(title="t2")["id"]
    assert st.update_message(other, msgs[0]["id"], "偷改") is None


def test_truncate_after_keeps_the_anchor(tmp_path):
    st = _store(tmp_path)
    cid, msgs = _seed(st)
    n = st.truncate_after(cid, msgs[0]["id"])
    assert n == 3
    assert [m["content"] for m in st.messages(cid)] == ["第一句"]


def test_truncate_include_drops_the_anchor(tmp_path):
    st = _store(tmp_path)
    cid, msgs = _seed(st)
    n = st.truncate_after(cid, msgs[1]["id"], include=True)
    assert n == 3
    assert [m["content"] for m in st.messages(cid)] == ["第一句"]


def test_truncate_does_not_touch_other_chats(tmp_path):
    st = _store(tmp_path)
    cid, msgs = _seed(st)
    other = st.create(title="t2")["id"]
    st.append(other, "user", "别人的话")
    st.truncate_after(cid, msgs[0]["id"])
    assert [m["content"] for m in st.messages(other)] == ["别人的话"]


def test_history_after_edit_uses_new_text(tmp_path):
    st = _store(tmp_path)
    cid, msgs = _seed(st)
    st.update_message(cid, msgs[2]["id"], "换个说法")
    st.truncate_after(cid, msgs[2]["id"])
    hist = st.history(cid)
    assert hist[-1]["content"] == "换个说法"
    assert "回答二" not in [h["content"] for h in hist]


# ---------- 接口与页面 ----------
def test_web_exposes_message_edit_and_truncate():
    src = (SRC / "web.py").read_text(encoding="utf-8")
    assert '/api/chats/<cid>/messages/<int:mid>' in src
    assert '/api/chats/<cid>/truncate' in src
    assert 'payload.get("echo", True) is not False' in src, "编辑后重发不能把同一句话存两遍"
    assert '"mid": saved.get("id")' in src, "done 不带消息 id，页面就挂不上操作条"
    assert '"mid": usermid' in src, "user 消息的 id 不回传，编辑和重新生成不知道从哪截断"
    # after=0 会把整段会话删干净，这个必须拦住
    assert "if mid <= 0:" in src


def test_chat_page_has_message_actions():
    html = (TPL / "chat.html").read_text(encoding="utf-8")
    # 按钮是图标不是文字，文字只留在 title/aria-label 里
    for key in ["copy", "resend", "edit", "regen"]:
        assert ("%s: '<svg" % key) in html, key
    for text in ["复制这段内容", "放回输入框", "从这儿往后重新跑", "重新回答一遍"]:
        assert text in html, text
    assert "b.innerHTML = ICON[icon]" in html
    assert "navigator.clipboard.writeText" in html
    assert "document.execCommand('copy')" in html, "http 下没有剪贴板 API，要留兜底"
    assert "/messages/' + m.id" in html
    assert "/truncate" in html


def test_chat_page_renames_title():
    html = (TPL / "chat.html").read_text(encoding="utf-8")
    assert 'id="titleEdit"' in html
    assert "function editTitle(" in html
    assert "method: 'PATCH'" in html


def test_regenerate_requires_message_id():
    html = (TPL / "chat.html").read_text(encoding="utf-8")
    assert "if (!text || !uid) return;" in html, "没有 id 就截断会把整段会话删掉"
    assert "meObj.id = ev.mid" in html, "发出去的话要回填 id，否则按钮不知道切哪条"


def test_message_meta_is_readable():
    """消息底下的小字是给人看的，不能直接甩 op 名（projects_list 这种）。"""
    src = (SRC / "web.py").read_text(encoding="utf-8")
    assert "_OP_ZH" in src and "_acts_line(acts)" in src
    import autoloop.factory.web as w
    assert w._acts_line([{"op": "projects_list", "ok": True}]) == "查了项目清单"
    assert w._acts_line([{"op": "run", "ok": False}]) == "发起了执行（没成功）"
    assert w._acts_line([{"op": "unknown_thing", "ok": True}]) == ""


def test_no_error_code_under_message():
    """not_understood / project_ambiguous 这种错误码不该当小字挂到消息底下。"""
    src = (SRC / "web.py").read_text(encoding="utf-8")
    # append 后面还挂了 dur= 之类的关键字参数，所以只认前半段：meta 位必须是空字符串
    assert 'chats.append(cid, "bot", msg, ""' in src, "错误码别存成 meta"
    html = (TPL / "chat.html").read_text(encoding="utf-8")
    assert "function cleanMeta(" in html
    assert "/^[a-z][a-z0-9_]*$/i.test(t)" in html, "老数据里的蛇形标识也要挡掉"
    # 小字现在统一从 meta.line 取、过一遍 cleanMeta（早先是整条 meta 过一遍）
    assert "cleanMeta(pm.line)" in html
    assert "var _meta = cleanMeta(ev.meta)" in html
