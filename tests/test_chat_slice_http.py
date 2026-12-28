"""摘录分享走一遍真接口：选中的几条 → 链接 → 不带口令打开能看，其余的不出现。

纯函数测过还不够：「只分享选中的」最容易错的地方是路由那一层——把整段会话
的 slug 和摘录的 slug 弄混，或者页面把整段都摆出来。
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path


class SliceShareTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.old_home = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)

        from autoloop.authkey import hash_token
        config = {
            "agents": {}, "channels": {}, "notify": [],
            "hub": {"host": "127.0.0.1", "port": 4188, "requireAuth": True,
                    "accessTokenHash": hash_token("secret")},
        }
        (self.home / "config.json").write_text(json.dumps(config, ensure_ascii=False),
                                               encoding="utf-8")

        from autoloop.config import Config
        from autoloop.kernel import Kernel
        from autoloop.sources.http import HttpSource
        from autoloop.store import Store
        from autoloop.webapp import create_app

        self.config = Config.load(self.home / "config.json")
        self.store = Store(self.home / "autoloop.db")
        self.kernel = Kernel(self.config, self.store)
        self.source = HttpSource(self.kernel, self.config, {})
        self.app = create_app(self.source)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()
        self.auth = {"Authorization": "Bearer secret"}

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

    def _chat(self) -> tuple[str, list[int]]:
        cid = self.client.post("/factory/api/chats", json={"title": "排查 502"},
                               headers=self.auth).get_json()["chat"]["id"]
        # 机器人那两条走库里直接写：/messages 只落「人说的话」，这里要的是一段有问有答的会话
        from autoloop.factory.chats import ChatStore
        st = ChatStore(self.home / "chat.sqlite3")
        ids = [st.append(cid, "user", "先看日志")["id"],
               st.append(cid, "bot", "日志里是 502")["id"],
               st.append(cid, "bot", "这一大段不用给别人看")["id"]]
        return cid, ids

    def test_slice_link_shows_only_selected(self):
        cid, ids = self._chat()
        r = self.client.post(f"/factory/api/chats/{cid}/share-slice",
                             json={"ids": [ids[1], ids[0]]}, headers=self.auth)
        body = r.get_json()
        assert body["ok"] and body["count"] == 2, body
        slug = body["slug"]
        assert body["url"].endswith("/s/m/" + slug)

        page = self.client.get(f"/s/m/{slug}")          # 故意不带口令
        assert page.status_code == 200
        html = page.get_data(as_text=True)
        assert "先看日志" in html and "日志里是 502" in html
        assert "这一大段不用给别人看" not in html, "没选的那句不能跟着露出去"
        assert "摘录" in html
        assert page.headers.get("X-Robots-Tag", "").startswith("noindex")

    def test_slice_missing_slug_is_404(self):
        assert self.client.get("/s/m/nope").status_code == 404

    def test_slice_rejects_foreign_ids(self):
        cid, _ = self._chat()
        r = self.client.post(f"/factory/api/chats/{cid}/share-slice",
                             json={"ids": [999999]}, headers=self.auth)
        assert r.status_code == 404
        assert r.get_json().get("error") == "slice_empty" or r.status_code == 404

    def test_slice_empty_body(self):
        cid, _ = self._chat()
        r = self.client.post(f"/factory/api/chats/{cid}/share-slice", json={"ids": []},
                             headers=self.auth)
        assert r.status_code == 400

    def test_slice_needs_token(self):
        cid, ids = self._chat()
        r = self.client.post(f"/factory/api/chats/{cid}/share-slice",
                             json={"ids": ids[:1]},
                             environ_base={"REMOTE_ADDR": "192.168.1.20"})
        assert r.status_code == 401, "摘录也是「把内容发出去」，不能凭 id 免口令"
