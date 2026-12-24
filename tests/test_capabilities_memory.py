"""能力清单与长期记忆：现算的东西要真的算得对，记下的东西要真的记得住。

这两块都是「Agent 自我认知」的地基：
- 能力清单错了 → Agent 会说「我做不了」，而人知道其实能做；
- 记忆错了 → 人会以为它在演，反复教同一件事。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autoloop import connectors  # noqa: E402
from autoloop.config import Config  # noqa: E402
from autoloop.kernel import Kernel  # noqa: E402
from autoloop.sources.http import HttpSource  # noqa: E402
from autoloop.store import Store  # noqa: E402
from autoloop.webapp import create_app  # noqa: E402
from autoloop.factory import assistant, capabilities, memory  # noqa: E402


def _make_home() -> Path:
    home = Path(tempfile.mkdtemp()) / "home"
    home.mkdir(parents=True)
    (home / "config.json").write_text(json.dumps({
        "agents": {"fake": {"use": "command",
                            "command": [sys.executable, "-c", "print(1)"],
                            "chat": True}},
        "channels": {}, "notify": [],
        "hub": {"host": "127.0.0.1", "port": 4199},
    }), encoding="utf-8")
    return home


class _HomeCase(unittest.TestCase):
    def setUp(self):
        self.home = _make_home()
        old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        self.addCleanup(self._restore, old)
        self.config = Config.load(self.home / "config.json")
        self.kernel = Kernel(self.config, Store(self.home / "autoloop.db"))
        self.app = create_app(HttpSource(self.kernel, self.config, {}))
        self.c = self.app.test_client()

    @staticmethod
    def _restore(old):
        if old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = old


class CapabilitiesTest(_HomeCase):
    def test_every_action_is_documented(self):
        """新增动作却忘了写说明，Agent 就只能瞎猜用途 —— 这里直接红。"""
        acts = capabilities._actions()
        self.assertTrue(acts)
        missing = [a["name"] for a in acts if not a["documented"]]
        self.assertEqual(missing, [], f"这些动作没写进 _ACTION_DOC：{missing}")

    def test_action_list_from_code_not_copy(self):
        names = {a["name"] for a in capabilities._actions()}
        self.assertTrue({"create", "run", "task", "todo_add", "remember", "recall",
                         "forget"} <= names)

    def test_endpoints_come_from_url_map(self):
        # 请求上下文里才有 url_map，所以走真的 HTTP 接口，而不是直接调函数
        r = self.c.get("/factory/api/capabilities")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertTrue(body["ok"])
        paths = [e["path"] for e in body["endpoints"]]
        self.assertTrue(any(p.endswith("/api/capabilities") for p in paths), paths)
        self.assertTrue(all("/api/" in p for p in paths))
        self.assertNotIn("/factory/static/<path:filename>", paths)

    def test_skills_and_connectors_listed(self):
        r = self.c.get("/factory/api/capabilities")
        body = r.get_json()
        # 这两个是「有就列，没有就空」，但不能整块报错
        self.assertIsInstance(body["skills"], list)
        self.assertIsInstance(body["connectors"], list)

    def test_markdown_is_readable(self):
        r = self.c.get("/factory/api/capabilities.md")
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/markdown", r.headers["Content-Type"])
        text = r.get_data(as_text=True)
        self.assertIn("# autoloop 能力清单", text)
        self.assertIn("## 动作", text)
        self.assertIn("remember", text)

    def test_digest_is_short_enough_for_prompt(self):
        text = capabilities.digest()
        self.assertIn("这台机器能干什么", text)
        self.assertIn("动作（共", text)
        # 提示词是每轮都要付钱的：摘要撑到几千字就失去意义了
        self.assertLess(len(text), 3000)
        self.assertIn("remember", text)


class MemoryStoreTest(_HomeCase):
    def test_put_get_and_overwrite_keeps_history(self):
        memory.put("me", "王博", "称呼", "王博", actor="王博")
        row = memory.put("me", "王博", "称呼", "老王", actor="王博")
        self.assertEqual(row["value"], "老王")
        got = memory.get("me", "王博", "称呼")
        self.assertEqual(got["value"], "老王")
        hist = memory.history(got["id"])
        self.assertEqual([h["action"] for h in hist][:2], ["update", "add"])
        self.assertEqual(hist[0]["old"], "王博")

    def test_scopes_do_not_leak(self):
        memory.put("me", "王博", "称呼", "王博", actor="王博")
        memory.put("project", "p1", "测试命令", "pytest -q")
        memory.put("team", "", "部署机器", "10.0.0.8")
        me_only = [r["key"] for r in memory.listing(actor="王博")]
        self.assertIn("称呼", me_only)
        self.assertIn("部署机器", me_only)          # team 谁都看得到
        self.assertNotIn("测试命令", me_only)        # 项目记忆要带上项目
        with_p1 = [r["key"] for r in memory.listing(actor="王博", pid="p1")]
        self.assertIn("测试命令", with_p1)
        other = [r["key"] for r in memory.listing(actor="李四")]
        self.assertNotIn("称呼", other)              # 别人的个人记忆看不到

    def test_project_scope_needs_owner(self):
        with self.assertRaises(memory.MemoryError_):
            memory.put("project", "", "x", "y")

    def test_empty_key_or_value_rejected(self):
        for key, value in (("", "y"), ("  ", "y"), ("x", ""), ("x", "   ")):
            with self.assertRaises(memory.MemoryError_):
                memory.put("me", "王博", key, value)

    def test_forget_removes_and_reports(self):
        memory.put("me", "王博", "称呼", "王博")
        self.assertTrue(memory.forget("称呼", actor="王博"))
        self.assertIsNone(memory.get("me", "王博", "称呼"))
        self.assertIsNone(memory.forget("称呼", actor="王博"))

    def test_search_matches_key_and_value(self):
        memory.put("me", "王博", "称呼", "以后叫我老王")
        memory.put("me", "王博", "常用分支", "feat_softfactory")
        self.assertEqual([r["key"] for r in memory.search("老王", actor="王博")], ["称呼"])
        self.assertEqual([r["key"] for r in memory.search("soft", actor="王博")], ["常用分支"])
        self.assertEqual(memory.search("不存在的词", actor="王博"), [])

    def test_context_respects_budget_and_pin(self):
        for i in range(30):
            memory.put("team", "", f"条{i}", "x" * 40)
        memory.put("team", "", "必须记住", "y" * 100, pinned=True)
        lines = memory.context_lines(budget=300)
        text = "\n".join(lines)
        self.assertIn("必须记住", text)            # 钉住的一定在里面
        self.assertIn("另有", text)                 # 超预算的要有交代
        self.assertLess(len(text), 1200)

    def test_context_empty_when_nothing(self):
        self.assertEqual(memory.context_lines(actor="王博"), [])

    def test_clear_scope(self):
        memory.put("project", "p1", "a", "1")
        memory.put("project", "p1", "b", "2")
        self.assertEqual(memory.clear_scope("project", "p1"), 2)
        self.assertEqual(memory.listing(pid="p1"), [])

    def test_markdown_export(self):
        memory.put("me", "王博", "称呼", "老王")
        memory.put("team", "", "部署机器", "10.0.0.8")
        text = memory.markdown(actor="王博")
        self.assertIn("# 记忆", text)
        self.assertIn("关于你", text)
        self.assertIn("团队", text)

    def test_pin_is_tri_state(self):
        """钉住能钉也能取消：覆盖写时不传 pinned 要保住，传 False 要真取消。"""
        who = "王博"
        memory.put("me", who, "称呼", "老王", pinned=True)
        self.assertTrue(memory.get("me", who, "称呼")["pinned"])
        # Agent 重记同一个事实（没提钉不钉）不该顺手取消钉住
        memory.put("me", who, "称呼", "老王（改口叫王工）")
        self.assertTrue(memory.get("me", who, "称呼")["pinned"])
        # 页面上按「取消钉住」必须真的掉
        memory.put("me", who, "称呼", "老王（改口叫王工）", pinned=False)
        self.assertFalse(memory.get("me", who, "称呼")["pinned"])
        self.assertEqual(len(memory.listing(actor=who)), 1)


class MemoryActionTest(_HomeCase):
    """走对话动作那条线：模型给什么字段，就按什么记。

    _exec 的签名是 (svc, act, raw, args, pid, actor, ...)；记忆动作不碰 svc，传 None 就行。
    """

    def _exec(self, act: str, args: dict, raw: str = "", pid: str = "p1",
              actor: str = "王博"):
        return assistant._exec(None, act, raw, args, pid, actor)

    def test_remember_with_explicit_fields(self):
        res = self._exec("remember",
                         {"key": "称呼", "value": "叫我老王", "scope": "me"},
                         "记住以后叫我老王")
        self.assertIn("记住了", res["reply"])
        self.assertEqual(memory.get("me", "王博", "称呼")["value"], "叫我老王")

    def test_remember_infers_from_sentence(self):
        res = self._exec("remember", {}, "记住我叫王博")
        self.assertIn("记住了", res["reply"])
        rows = memory.listing(actor="王博")
        self.assertTrue(rows)
        self.assertIn("王博", rows[0]["value"])

    def test_remember_project_scope_uses_pid(self):
        self._exec("remember",
                   {"key": "测试命令", "value": "pytest -q", "scope": "project"},
                   "这个项目跑测试用 pytest -q")
        self.assertEqual(memory.get("project", "p1", "测试命令")["value"], "pytest -q")

    def test_remember_project_without_project_id_is_rejected(self):
        with self.assertRaises(assistant.FactoryError) as ctx:
            self._exec("remember", {"key": "x", "value": "y", "scope": "project"},
                       "记在项目上", pid="")
        self.assertEqual(ctx.exception.code, "memory_no_project")

    def test_recall_lists_and_searches(self):
        self._exec("remember", {"key": "称呼", "value": "老王"}, "记住")
        res = self._exec("recall", {}, "你还记得什么")
        self.assertIn("称呼", res["reply"])
        res = self._exec("recall", {"query": "不存在的"}, "")
        self.assertIn("没查到", res["reply"])

    def test_forget_then_recall(self):
        self._exec("remember", {"key": "称呼", "value": "老王"}, "记住")
        res = self._exec("forget", {"key": "称呼"}, "忘掉称呼")
        self.assertIn("忘掉了", res["reply"])
        res = self._exec("forget", {"key": "称呼"}, "忘掉称呼")
        self.assertIn("没记过", res["reply"])


class MemoryPromptTest(_HomeCase):
    def test_guardrail_allows_remembering(self):
        """第 11 条以前把「记住我叫什么」当试探拦掉，这是回归点。"""
        prompt = assistant._prompt("记住我叫王博", "现场")
        self.assertIn("记住我叫王博", prompt)          # 提示词里明确点了这类话要照做
        self.assertIn("remember", prompt)
        self.assertIn("别回「这句我不当指令执行」", prompt)

    def test_memory_goes_into_context(self):
        memory.put("me", "王博", "称呼", "老王")

        class _Svc:  # 只喂现场需要的那一点点：没有项目
            class store:
                @staticmethod
                def list_projects():
                    return []

        ctx, _env = assistant._gather_ctx(_Svc(), "你还记得我叫什么吗", actor="王博")
        self.assertIn("长期记忆", ctx)
        self.assertIn("称呼：老王", ctx)
        self.assertIn("这台机器能干什么", ctx)


class MemoryApiTest(_HomeCase):
    def test_write_then_read(self):
        # 团队档谁都看得到，用它验「写进去能读回来」；个人档按 IP 昵称隔离，见上面的作用域测试
        r = self.c.post("/factory/api/memory", json={
            "scope": "team", "key": "部署机器", "value": "10.0.0.8"})
        self.assertEqual(r.status_code, 200, r.get_json())
        r = self.c.get("/factory/api/memory")
        self.assertEqual(r.status_code, 200)
        keys = [i["key"] for i in r.get_json()["items"]]
        self.assertIn("部署机器", keys)

    def test_markdown(self):
        self.c.post("/factory/api/memory", json={
            "scope": "team", "key": "部署机器", "value": "10.0.0.8"})
        r = self.c.get("/factory/api/memory.md")
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/markdown", r.headers["Content-Type"])
        self.assertIn("部署机器", r.get_data(as_text=True))

    def test_forget_missing_is_404(self):
        r = self.c.post("/factory/api/memory", json={"act": "forget", "key": "没这条"})
        self.assertEqual(r.status_code, 404)

    def test_bad_scope_is_400(self):
        r = self.c.post("/factory/api/memory",
                        json={"scope": "universe", "key": "k", "value": "v"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.get_json()["code"], "memory_scope_bad")


if __name__ == "__main__":
    unittest.main()
