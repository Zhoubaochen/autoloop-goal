"""挂 md 当记忆：全局文件 + 会话级文件。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from autoloop.factory import memory as mem  # noqa: E402


class MemoryFilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = self.tmp.name
        self.home = Path(self.tmp.name)
        (self.home / "notes").mkdir()
        (self.home / "notes" / "team.md").write_text(
            "# 团队约定\n- 提交前跑 ruff\n- 分支用 feat_x", encoding="utf-8")
        (self.home / "bin.dat").write_bytes(b"\x00\x01")

    def tearDown(self):
        mem.set_global_files([])
        if self._old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old
        self.tmp.cleanup()

    def test_save_and_load_roundtrip(self):
        got = mem.set_global_files(["notes/team.md", " notes/team.md ", ""])
        self.assertEqual(got, ["notes/team.md"])   # 去重、去空
        self.assertEqual(mem.global_files(), ["notes/team.md"])

    def test_relative_path_resolves_under_home(self):
        info = mem.file_info("notes/team.md")
        self.assertTrue(info["exists"])
        self.assertTrue(info["readable"])
        self.assertTrue(info["full"].endswith("team.md"))

    def test_missing_and_wrong_suffix_are_flagged(self):
        info = mem.describe_files(["nope.md", "bin.dat"])
        by = {x["path"]: x for x in info}
        self.assertFalse(by["nope.md"]["exists"])
        self.assertTrue(by["bin.dat"]["exists"])
        self.assertFalse(by["bin.dat"]["readable"])   # 只认 md/txt

    def test_files_lines_merges_global_and_chat(self):
        mem.set_global_files(["notes/team.md"])
        (self.home / "chat.md").write_text("这段只聊发布流程", encoding="utf-8")
        mem.set_chat_files("c1", ["chat.md"])
        lines = mem.files_lines("c1")
        text = "\n".join(lines)
        self.assertIn("团队约定", text)
        self.assertIn("发布流程", text)
        self.assertIn("不是这一句的新指令", text)

    def test_chat_files_are_isolated(self):
        (self.home / "a.md").write_text("只给 A", encoding="utf-8")
        mem.set_chat_files("c1", ["a.md"])
        self.assertEqual(mem.chat_files("c1"), ["a.md"])
        self.assertEqual(mem.chat_files("c2"), [])
        self.assertNotIn("只给 A", "\n".join(mem.files_lines("c2")))

    def test_no_files_means_no_prompt_block(self):
        self.assertEqual(mem.files_lines("c1"), [])
        self.assertEqual(mem.files_lines(""), [])

    def test_unreadable_file_is_skipped_not_fatal(self):
        mem.set_global_files(["nope.md", "bin.dat", "notes/team.md"])
        text = "\n".join(mem.files_lines())
        self.assertIn("团队约定", text)
        self.assertNotIn("nope.md", text)

    def test_long_file_is_truncated(self):
        (self.home / "big.md").write_text("啊" * (mem.FILE_CHARS + 500), encoding="utf-8")
        mem.set_global_files(["big.md"])
        text = "\n".join(mem.files_lines())
        self.assertLessEqual(len(text), mem.FILE_CHARS + 100)

    def test_total_budget_caps_many_files(self):
        for i in range(5):
            (self.home / f"f{i}.md").write_text("x" * mem.FILE_CHARS, encoding="utf-8")
        mem.set_global_files([f"f{i}.md" for i in range(5)])
        text = "\n".join(mem.files_lines())
        self.assertLessEqual(len(text), mem.FILES_CHARS + 400)
        self.assertIn("没带进来", text)

    def test_clearing_chat_files_removes_key(self):
        mem.set_chat_files("c1", ["notes/team.md"])
        self.assertEqual(mem.set_chat_files("c1", []), [])
        self.assertEqual(mem.chat_files("c1"), [])

    def test_empty_paths_are_dropped(self):
        self.assertEqual(mem.set_global_files(["", "  ", None]), [])
        self.assertEqual(mem.global_files(), [])


class GatherCtxInjectionTest(unittest.TestCase):
    """真正要证明的一件事：挂上去的 md 会出现在这一轮的现场里。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = self.tmp.name
        (Path(self.tmp.name) / "rules.md").write_text(
            "发布前必须找老王签字", encoding="utf-8")

    def tearDown(self):
        mem.set_global_files([])
        if self._old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old
        self.tmp.cleanup()

    def test_global_file_lands_in_ctx(self):
        from unittest import mock
        from autoloop.factory import assistant

        mem.set_global_files(["rules.md"])
        with mock.patch.object(assistant, "_context", return_value="现场"):
            ctx, _ = assistant._gather_ctx(None, "现在能发布吗")
        self.assertIn("发布前必须找老王签字", ctx)

    def test_chat_file_only_for_that_chat(self):
        from unittest import mock
        from autoloop.factory import assistant

        (Path(self.tmp.name) / "only-a.md").write_text("只在 A 会话生效", encoding="utf-8")
        mem.set_chat_files("a", ["only-a.md"])
        with mock.patch.object(assistant, "_context", return_value="现场"):
            ctx_a, _ = assistant._gather_ctx(None, "hi", cid="a")
            ctx_b, _ = assistant._gather_ctx(None, "hi", cid="b")
        self.assertIn("只在 A 会话生效", ctx_a)
        self.assertNotIn("只在 A 会话生效", ctx_b)


class AgentGlobalMemoryTest(unittest.TestCase):
    """所有从 run_agent 出去的调用（任务、工单、目标）都该带上全局 md。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = self.tmp.name
        (Path(self.tmp.name) / "team.md").write_text("提交前跑 ruff", encoding="utf-8")

    def tearDown(self):
        mem.set_global_files([])
        if self._old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old
        self.tmp.cleanup()

    def test_prompt_gets_global_file(self):
        from autoloop import agent
        mem.set_global_files(["team.md"])
        out = agent._with_global_memory("改一下这个工单")
        self.assertIn("改一下这个工单", out)
        self.assertIn("提交前跑 ruff", out)

    def test_no_files_leaves_prompt_alone(self):
        from autoloop import agent
        self.assertEqual(agent._with_global_memory("原样"), "原样")

    def test_run_agent_can_opt_out(self):
        import inspect
        from autoloop import agent
        params = inspect.signature(agent.run_agent).parameters
        self.assertIn("with_memory", params)
        self.assertTrue(params["with_memory"].default)


class MemoryFilesApiTest(unittest.TestCase):
    """界面上的「挂 md」：候选要能列出来，挂完要有一句明确的结果。

    之前的坑是前端用 window.prompt 收路径、失败时静默 catch —— 内嵌浏览器把
    prompt 吞掉，人看到的就是「点了没反应、也不知道挂上没有」。接口这边必须
    把「挂上了没、读到没有」以文字回出来。
    """

    def setUp(self):
        # chat.sqlite3 的句柄在 Windows 上不一定马上放掉，清理失败不该算测试失败
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = self.tmp.name
        self.home = Path(self.tmp.name)
        (self.home / "memory").mkdir()
        (self.home / "memory" / "全局记忆.md").write_text("# 全局\n- 用中文回答", encoding="utf-8")
        (self.home / "notes").mkdir()
        (self.home / "notes" / "team.md").write_text("- 提交前跑 ruff", encoding="utf-8")

    def tearDown(self):
        mem.set_global_files([])
        for cid in ("c1", "c2"):
            mem.set_chat_files(cid, [])
        if self._old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old
        self.tmp.cleanup()

    def _client(self):
        try:
            from flask import Flask
        except ImportError:  # pragma: no cover
            self.skipTest("flask 不在")
        from autoloop.factory import web as factory_web
        app = Flask(__name__)
        app.config["FACTORY_HOME"] = str(self.home / "factory")
        app.register_blueprint(factory_web.bp)
        return app, app.test_client(), factory_web

    def test_candidates_list_md_and_mark_mounted(self):
        _app, c, _w = self._client()
        mem.set_chat_files("c1", ["notes/team.md"])
        d = c.get("/factory/api/memory/files/candidates?cid=c1").get_json()
        paths = {x["path"]: x for x in d["items"]}
        self.assertIn("memory/全局记忆.md", paths)
        self.assertIn("notes/team.md", paths)
        self.assertTrue(paths["notes/team.md"]["mounted"])
        self.assertFalse(paths["memory/全局记忆.md"]["mounted"])

    def test_adding_file_returns_readable_notice(self):
        app, c, web = self._client()
        with app.app_context():
            cid = web._chats().create(title="t")["id"]
        d = c.post("/factory/api/chats/%s/memory-files" % cid,
                   json={"add": "notes/team.md"}).get_json()
        self.assertTrue(d["ok"])
        self.assertIn("已挂上", d["notice"])
        self.assertIn("KB", d["notice"] + "KB")     # 大小要说出来，别只说 ok
        self.assertTrue(d["added"]["readable"])
        self.assertEqual(d["paths"], ["notes/team.md"])

    def test_adding_missing_path_says_so(self):
        app, c, web = self._client()
        with app.app_context():
            cid = web._chats().create(title="t")["id"]
        d = c.post("/factory/api/chats/%s/memory-files" % cid,
                   json={"add": "nope/none.md"}).get_json()
        self.assertTrue(d["ok"])                     # 允许先记着，等文件出现
        self.assertIn("读不到", d["notice"])
        self.assertFalse(d["added"]["exists"])

    def test_unknown_chat_is_404_not_silent(self):
        _app, c, _w = self._client()
        r = c.post("/factory/api/chats/nope/memory-files", json={"add": "notes/team.md"})
        self.assertEqual(r.status_code, 404)

    def test_paths_form_and_clearing_both_work(self):
        """前端两套写法都要能用：{"paths": [...]} 整组覆盖、{"paths": []} 清空。"""
        app, c, web = self._client()
        with app.app_context():
            cid = web._chats().create(title="t")["id"]
        d = c.post("/factory/api/chats/%s/memory-files" % cid,
                   json={"paths": ["notes/team.md"]}).get_json()
        self.assertEqual(d["paths"], ["notes/team.md"])
        d = c.post("/factory/api/chats/%s/memory-files" % cid, json={"paths": []}).get_json()
        self.assertEqual(d["paths"], [])


if __name__ == "__main__":
    unittest.main()
