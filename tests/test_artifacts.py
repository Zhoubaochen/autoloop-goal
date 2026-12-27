"""交付物：项目里 Agent 写出来的文档，怎么列、怎么安全地读、怎么分享出去。

口径：只认 ``<home>/artifacts/<pid>/`` 这一个目录；路径里带 ``..`` 或分隔符的一律不认；
分享链接是 HMAC 签名的，签名不对就 404；打开时加 CSP sandbox，页面里的脚本调不动本站接口。
"""
import json
import os
import tempfile
import unittest
from pathlib import Path


def _write(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class ArtifactsUnitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.old_home = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        from autoloop.factory import artifacts
        self.art = artifacts
        d = artifacts.folder("p1")
        (d / "洞察.html").write_text("<html><head><title>本周洞察</title></head><body>x</body></html>",
                                  encoding="utf-8")
        (d / "周报.md").write_text("# 第 48 周\n正文", encoding="utf-8")
        (d / "数据.csv").write_text("a,b\n1,2", encoding="utf-8")
        (d / "笔记.txt").write_text("只给人看", encoding="utf-8")
        (d / "无关.exe").write_bytes(b"MZ")

    def tearDown(self):
        if self.old_home is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self.old_home

    def test_listing_only_known_kinds(self):
        items = self.art.listing("p1")
        names = {i["name"] for i in items}
        self.assertIn("洞察.html", names)
        self.assertIn("周报.md", names)
        self.assertIn("数据.csv", names)
        self.assertNotIn("无关.exe", names)

    def test_titles_come_from_content(self):
        by = {i["name"]: i for i in self.art.listing("p1")}
        self.assertEqual(by["洞察.html"]["title"], "本周洞察")
        self.assertEqual(by["周报.md"]["title"], "第 48 周")
        self.assertEqual(by["数据.csv"]["kind"], "sheet")

    def test_traversal_is_rejected(self):
        for bad in ("../home/config.json", "..\\x.md", "a/b.md", "", ".", ".."):
            self.assertIsNone(self.art.resolve("p1", bad), bad)

    def test_other_project_does_not_leak(self):
        d = self.art.folder("p2")
        (d / "私有.md").write_text("# 别人看不到", encoding="utf-8")
        names = {i["name"] for i in self.art.listing("p1")}
        self.assertNotIn("私有.md", names)

    def test_share_token_is_stable_and_checkable(self):
        t1 = self.art.token("p1", "洞察.html")
        t2 = self.art.token("p1", "洞察.html")
        self.assertEqual(t1, t2)
        self.assertTrue(self.art.check("p1", "洞察.html", t1))
        self.assertFalse(self.art.check("p1", "洞察.html", t1[:-1] + "0"))
        self.assertFalse(self.art.check("p1", "周报.md", t1))   # 换个文件就不认

    def test_prompt_lines_point_at_the_folder(self):
        text = "\n".join(self.art.prompt_lines("p1"))
        self.assertIn(str(self.art.folder("p1")), text)
        self.assertIn("Slack", text)

    def test_prompt_lines_give_an_openable_url(self):
        # 只给目录等于没给：Agent 会照着报一条本机路径，人点不开。
        text = "\n".join(self.art.prompt_lines("p1"))
        self.assertIn("/factory/api/projects/p1/artifacts/raw/", text)
        self.assertIn("127.0.0.1:4200", text)

    def test_chat_renders_artifact_cards_from_paths(self):
        # 老消息只留了本地路径的，前端也要能补出可点的卡；正则与前端保持一致的口径
        html = (Path(__file__).resolve().parents[1] / "autoloop" / "templates" / "chat.html").read_text("utf-8")
        self.assertIn("function attachArtifacts", html)
        self.assertIn("attachArtifacts(el, text)", html)
        self.assertIn("attachArtifacts(node, got)", html)
        self.assertIn("/artifacts/raw/", html)

    def test_revoke_kills_the_old_link(self):
        old = self.art.token("p1", "洞察.html")
        self.assertTrue(self.art.check("p1", "洞察.html", old))
        self.art.set_share("p1", "洞察.html", False)
        # 收回之后：老链接立刻不认，列表里也不再给链接
        self.assertFalse(self.art.check("p1", "洞察.html", old))
        item = {i["name"]: i for i in self.art.listing("p1")}["洞察.html"]
        self.assertFalse(item["shared"])
        self.assertEqual(item["share"], "")

    def test_restore_gives_a_different_link(self):
        old = self.art.token("p1", "洞察.html")
        self.art.set_share("p1", "洞察.html", False)
        self.art.set_share("p1", "洞察.html", True)
        new = self.art.token("p1", "洞察.html")
        # 恢复出来的必须是新链接：手里留着老链接的人也进不来
        self.assertNotEqual(old, new)
        self.assertFalse(self.art.check("p1", "洞察.html", old))
        self.assertTrue(self.art.check("p1", "洞察.html", new))
        item = {i["name"]: i for i in self.art.listing("p1")}["洞察.html"]
        self.assertTrue(item["shared"])
        self.assertTrue(item["share"].startswith("/s/a/p1/"))


class ArtifactsRouteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()
        (self.tmp / "work").mkdir()
        _write(self.home / "config.json", {
            "agents": {"fake": {"use": "icode", "binary": [], "timeout": 30}},
            "channels": {}, "notify": [],
            "hub": {"host": "127.0.0.1", "port": 4188},
        })
        self.old_home = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)

        from autoloop.config import Config
        from autoloop.kernel import Kernel
        from autoloop.store import Store
        from autoloop.sources.http import HttpSource
        from autoloop.webapp import create_app
        self.config = Config.load(self.home / "config.json")
        self.store = Store(self.home / "autoloop.db")
        self.kernel = Kernel(self.config, self.store)
        self.kernel.reload_rules()
        self.source = HttpSource(self.kernel, self.config, {})
        self.app = create_app(self.source)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()
        from autoloop.factory import artifacts
        self.art = artifacts
        d = artifacts.folder("p1")
        (d / "洞察.html").write_text("<html><head><title>洞</title></head><body>ok</body></html>",
                                  encoding="utf-8")

    def tearDown(self):
        try:
            self.kernel.stop()
        except Exception:
            pass
        try:
            self.store.close()
        except Exception:
            pass
        if self.old_home is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self.old_home

    def test_list_route(self):
        d = self.client.get("/factory/api/projects/p1/artifacts").get_json()
        self.assertTrue(d["ok"])
        self.assertEqual(len(d["items"]), 1)
        self.assertTrue(d["items"][0]["share"].startswith("/s/a/p1/"))

    def test_raw_route_serves_html_sandboxed(self):
        r = self.client.get("/factory/api/projects/p1/artifacts/raw/洞察.html")
        self.assertEqual(r.status_code, 200)
        self.assertIn("sandbox", r.headers.get("Content-Security-Policy", ""))
        self.assertIn("text/html", r.headers.get("Content-Type", ""))

    def test_raw_route_404_for_traversal(self):
        r = self.client.get("/factory/api/projects/p1/artifacts/raw/..%2F..%2Fconfig.json")
        self.assertEqual(r.status_code, 404)

    def test_share_link_works_with_token(self):
        tok = self.art.token("p1", "洞察.html")
        ok = self.client.get(f"/s/a/p1/洞察.html?t={tok}")
        self.assertEqual(ok.status_code, 200)
        self.assertIn("ok", ok.get_data(as_text=True))
        bad = self.client.get("/s/a/p1/洞察.html?t=nope")
        self.assertEqual(bad.status_code, 404)

    def test_share_route_404_after_revoke_and_back_after_restore(self):
        tok = self.art.token("p1", "洞察.html")
        self.assertEqual(self.client.get(f"/s/a/p1/洞察.html?t={tok}").status_code, 200)
        # 界面上点「取消分享」
        r = self.client.post("/factory/api/projects/p1/artifacts/share",
                             json={"name": "洞察.html", "on": False})
        self.assertTrue(r.get_json()["ok"])
        self.assertFalse(r.get_json()["shared"])
        gone = self.client.get(f"/s/a/p1/洞察.html?t={tok}")
        self.assertEqual(gone.status_code, 404)
        self.assertIn("收回", gone.get_data(as_text=True))
        # 再点「恢复分享」：还是能看，但链接换了
        r2 = self.client.post("/factory/api/projects/p1/artifacts/share",
                              json={"name": "洞察.html", "on": True})
        self.assertTrue(r2.get_json()["shared"])
        fresh = r2.get_json()["share"]
        self.assertIn("?t=", fresh)
        self.assertEqual(self.client.get(fresh).status_code, 200)
        self.assertEqual(self.client.get(f"/s/a/p1/洞察.html?t={tok}").status_code, 404)

    def test_share_route_rejects_missing_file(self):
        r = self.client.post("/factory/api/projects/p1/artifacts/share",
                             json={"name": "不存在.md", "on": False})
        self.assertEqual(r.status_code, 404)


if __name__ == "__main__":
    unittest.main()
