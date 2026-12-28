"""会话只读分享：左边列表点一下拿到一条链接，别人打开只能看、不能说话。

为什么不做成「导出 HTML」：链接要能撤，撤下立刻失效；导出成文件发出去就收不回来。
为什么不用工单分享那条路：工单分享只听本机时干脆不给链接，会话分享得把链接照给，
同时说明「现在别人打不开」，否则人点了复制什么也没拿到，不知道是没开还是网不通。
"""

from __future__ import annotations

from pathlib import Path

from autoloop.factory.chats import ChatStore

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "autoloop" / "factory" / "web.py"
HTML = ROOT / "autoloop" / "templates" / "chat.html"
SHARE_TPL = ROOT / "autoloop" / "templates" / "share_chat.html"


def _store(tmp_path) -> ChatStore:
    return ChatStore(tmp_path / "chat.sqlite3")


def test_share_on_is_idempotent(tmp_path):
    st = _store(tmp_path)
    cid = st.create(title="要发出去的这段")["id"]
    assert st.share(cid)["on"] is False
    a = st.share_on(cid, "slug-one")
    b = st.share_on(cid, "slug-two")
    # 再点一次不能换链接：发出去的旧链接不该突然失效
    assert a["slug"] == "slug-one" and b["slug"] == "slug-one"


def test_share_resolves_back_to_chat(tmp_path):
    st = _store(tmp_path)
    cid = st.create(title="反查")["id"]
    st.append(cid, "user", "你好")
    st.share_on(cid, "abc123")
    assert st.by_slug("abc123") == cid
    assert st.by_slug("nope") == ""


def test_share_off_kills_the_link(tmp_path):
    st = _store(tmp_path)
    cid = st.create()["id"]
    st.share_on(cid, "abc123")
    st.share_off(cid)
    assert st.share(cid)["on"] is False
    assert st.by_slug("abc123") == ""


def test_delete_chat_also_drops_share(tmp_path):
    st = _store(tmp_path)
    cid = st.create()["id"]
    st.share_on(cid, "abc123")
    st.delete(cid)
    # 会话删了链接还能翻到内容是最不能出的问题
    assert st.by_slug("abc123") == ""


def test_shared_map_marks_only_shared(tmp_path):
    st = _store(tmp_path)
    a = st.create(title="a")["id"]
    b = st.create(title="b")["id"]
    st.share_on(a, "sa")
    m = st.shared_map()
    assert m.get(a) == "sa" and b not in m


def test_backend_routes_and_permission():
    py = WEB.read_text("utf-8")
    assert "/api/chats/<cid>/share" in py
    # 分享是「把内容给人看」，必须按同一条可见性判据挡：不能凭 id 分享别人的会话
    seg = py.split("def api_chat_share_on")[1].split("@bp.post(\"/api/chats\")")[0]
    assert "_chat_visible(cid)" in seg
    # 只读页走免登录的 share_bp，并且明确不让搜索引擎收录
    assert '@share_bp.get("/s/c/<slug>")' in py
    seg2 = py.split("def share_chat_page")[1].split("@bp.get(\"/api/projects")[0]
    assert "noindex" in seg2 and "no-store" in seg2


def test_share_page_is_read_only():
    tpl = SHARE_TPL.read_text("utf-8")
    # 只读页不能出现输入框和发送按钮，否则「只读」就是一句口号
    assert "<textarea" not in tpl and "<input" not in tpl
    assert "contenteditable" not in tpl
    assert "只读" in tpl


def test_frontend_has_share_entry():
    html = HTML.read_text("utf-8")
    assert "ch-share" in html
    assert "function shareChat(" in html
    # 已分享的那条要一直亮着，不用点开才知道发过
    assert ".ch-share.on" in html
    # 只监听本机时必须当场说清楚，不能让人以为已经发出去了
    assert "只监听本机" in html
    # 撤下分享要有入口，不能只有开没有关
    assert "function unshareChat(" in html and "取消分享" in html
