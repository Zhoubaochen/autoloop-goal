"""会话不能删，只能归档。

用户原话：「把会话删除的功能去掉，避免有人乱删」。
理由：多人共用一台机器，删掉的是所有人能翻到的那份历史，且不可逆、无从追。
所以不是把按钮藏起来（接口留着照样能删），而是连接口一起拒掉，并给出
「用归档」这句话。
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "autoloop" / "factory" / "web.py"
HTML = ROOT / "autoloop" / "templates" / "chat.html"


def test_api_refuses_delete():
    py = WEB.read_text("utf-8")
    seg = py.split('@bp.delete("/api/chats/<cid>")')[1].split("@bp.get(")[0]
    # 光藏按钮没用：接口还能删就照样删得掉
    assert "_chats().delete(cid)" not in seg
    assert "chat_no_delete" in seg
    assert "403" in seg
    # 拒绝的时候要告诉人该怎么办
    assert "归档" in seg


def test_frontend_has_no_delete_entry():
    html = HTML.read_text("utf-8")
    assert "ch-del" not in html
    assert "function delChat(" not in html
    # 归档留下：不想看见会话就从列表里收起来，随时能移回
    assert "function setArchived(" in html


def test_archive_still_works():
    # 删掉了「删除」，就必须保证「归档」这条退路是通的
    py = WEB.read_text("utf-8")
    assert "/api/chats/<cid>/archive" in py
    assert "def api_chat_archive" in py
