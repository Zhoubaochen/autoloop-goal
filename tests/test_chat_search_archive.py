"""会话列表的「搜得到」和「收得起来」。

两件事要锁住：
- 搜索：标题和正文都要能搜到；带 % _ 的输入不能变成通配符把整库捞出来；
  命中正文的会话要带 hit=content，否则人看不出这条为什么被搜出来。
- 归档：只是从活动列表挪走，消息一条不删；默认列表看不见它，
  但搜索还能搜到（否则归档就等于删除），updated 也不该被动。
"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from autoloop.factory.chats import ChatStore


def _store(tmp_path) -> ChatStore:
    return ChatStore(Path(tmp_path) / "chat.sqlite3")


def _seed(st: ChatStore, title: str, said: str = "") -> str:
    cid = st.create(title=title)["id"]
    if said:
        st.append(cid, "user", said)
    return cid


# ---------- 存储层 ----------
def test_search_matches_title_and_body(tmp_path):
    st = _store(tmp_path)
    a = _seed(st, "部署流程")
    b = _seed(st, "随口一问", "epoch 作废是立即生效的吗")
    c = _seed(st, "别的会话", "无关内容")

    by_title = st.list(q="部署")
    assert [r["id"] for r in by_title] == [a]
    assert by_title[0]["hit"] == "title"

    by_body = st.list(q="epoch")
    assert [r["id"] for r in by_body] == [b]
    # 正文命中：标题上看不出来，必须标出来
    assert by_body[0]["hit"] == "content"
    assert c not in [r["id"] for r in by_body]


def test_search_treats_wildcards_as_text(tmp_path):
    """搜「%」不能把全部会话捞出来，搜「_」也不能匹配任意一个字。"""
    st = _store(tmp_path)
    a = _seed(st, "折扣 50% 的事")
    _seed(st, "另一段会话")
    assert [r["id"] for r in st.list(q="50%")] == [a]
    assert st.list(q="%") and len(st.list(q="%")) == 1
    assert st.list(q="_") == []


def test_archive_hides_from_active_but_keeps_search(tmp_path):
    st = _store(tmp_path)
    a = _seed(st, "早就完事的会话", "签名怎么作废")
    before = st.list(archived=False)[0]

    assert st.set_archived(a, True) is True
    assert st.list(archived=False) == []
    assert [r["id"] for r in st.list(archived=True)] == [a]
    # 归档不是删除：搜索还找得到，消息还在
    assert [r["id"] for r in st.list(q="签名")] == [a]
    assert len(st.messages(a)) == 1
    # updated 不该被归档动作刷新，否则列表排序会被「归档」这个动作搅乱
    assert st.list(archived=True)[0]["updated"] == before["updated"]

    counts = st.counts()
    assert counts == {"active": 0, "archived": 1}

    assert st.set_archived(a, False) is True
    assert st.counts() == {"active": 1, "archived": 0}
    assert st.get(a)["archived_at"] in ("", None)


def test_archive_unknown_chat_is_false(tmp_path):
    st = _store(tmp_path)
    assert st.set_archived("nope", True) is False


# ---------- 接口层 ----------
class ChatApi(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.old_home = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        from autoloop.config import Config
        from autoloop.kernel import Kernel
        from autoloop.store import Store
        from autoloop.sources.http import HttpSource
        from autoloop.webapp import create_app
        cfg = self.home / "config.json"
        cfg.write_text('{"agents": {}, "channels": {}, "notify": [],'
                       ' "hub": {"host": "127.0.0.1", "port": 4190}}', encoding="utf-8")
        self.config = Config.load(cfg)
        self.store = Store(self.home / "autoloop.db")
        self.kernel = Kernel(self.config, self.store)
        self.app = create_app(HttpSource(self.kernel, self.config, {}))
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        if self.old_home is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self.old_home
        try:
            self.store.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _mk(self, title: str, said: str = "") -> str:
        r = self.client.post("/factory/api/chats", json={"title": title})
        cid = r.get_json()["chat"]["id"]
        if said:
            from autoloop.factory.chats import ChatStore
            st = ChatStore(self.home / "chat.sqlite3")
            st.append(cid, "user", said)
        return cid

    def test_list_defaults_to_active_and_carries_counts(self):
        a = self._mk("会话甲")
        b = self._mk("会话乙")
        before = self.client.get("/factory/api/chats").get_json()
        self.assertTrue(before["ok"])
        # 默认只给活跃的，并且带上归档计数（侧栏不用再发一次请求）
        self.assertIn("counts", before)
        self.assertEqual(before["counts"]["archived"], 0)
        self.assertEqual({r["id"] for r in before["chats"]}, {a, b})

        r = self.client.post(f"/factory/api/chats/{a}/archive", json={"on": True})
        body = r.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["counts"], {"active": 1, "archived": 1})

        after = self.client.get("/factory/api/chats").get_json()
        self.assertEqual([r["id"] for r in after["chats"]], [b])
        only_arc = self.client.get("/factory/api/chats?archived=1").get_json()
        self.assertEqual([r["id"] for r in only_arc["chats"]], [a])

    def test_search_finds_archived_and_flags_body_hits(self):
        a = self._mk("无关标题", "分享链接的签名是怎么作废的")
        b = self._mk("分享链接说明")
        self.client.post(f"/factory/api/chats/{a}/archive", json={"on": True})

        got = self.client.get("/factory/api/chats?q=签名").get_json()
        rows = {r["id"]: r for r in got["chats"]}
        # 归档了但搜得到：归档只影响「默认列表」，不影响「找回」
        self.assertIn(a, rows)
        self.assertEqual(rows[a]["hit"], "content")

        got2 = self.client.get("/factory/api/chats?q=分享").get_json()
        rows2 = {r["id"]: r for r in got2["chats"]}
        self.assertEqual(rows2[b]["hit"], "title")

    def test_archive_unknown_is_404(self):
        r = self.client.post("/factory/api/chats/cnope/archive", json={"on": True})
        self.assertEqual(r.status_code, 404)
        self.assertFalse(r.get_json()["ok"])
