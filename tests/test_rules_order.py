"""自动化任务列表：拖拽排序 + 置顶。

用户诉求：任务多了以后顺序不可控，想手动拖，想把常用的钉在最前面。
这一轮盯：顺序真的写回 rules.json、置顶真的排最前、编辑/复制不把置顶弄丢。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autoloop.config import Config  # noqa: E402
from autoloop.kernel import Kernel  # noqa: E402
from autoloop.sources.http import HttpSource  # noqa: E402
from autoloop.store import Store  # noqa: E402
from autoloop.webapp import create_app  # noqa: E402


class RulesOrderTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp()) / "home"
        self.home.mkdir()
        self._write_rules([
            {"name": "a", "when": {"manual": True}, "prompt": "x"},
            {"name": "b", "when": {"manual": True}, "prompt": "x"},
            {"name": "c", "when": {"manual": True}, "prompt": "x"},
        ])
        (self.home / "config.json").write_text(json.dumps({
            "agents": {"fake": {"use": "command",
                                "command": [sys.executable, "-c", "print(1)"]}},
            "channels": {}, "notify": [],
            "hub": {"host": "127.0.0.1", "port": 4199},
        }), encoding="utf-8")
        old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        self.addCleanup(self._restore_home, old)

        self.config = Config.load(self.home / "config.json")
        self.kernel = Kernel(self.config, Store(self.home / "autoloop.db"))
        self.kernel.reload_rules()
        self.source = HttpSource(self.kernel, self.config, {})
        self.c = create_app(self.source).test_client()

    @staticmethod
    def _restore_home(old):
        if old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = old

    def _write_rules(self, rules):
        (self.home / "rules.json").write_text(
            json.dumps({"rules": rules}, ensure_ascii=False), encoding="utf-8")

    def _rules(self):
        return json.loads((self.home / "rules.json").read_text(encoding="utf-8"))["rules"]

    def _names(self):
        return [r["name"] for r in self._rules()]

    def _listed(self):
        return self.c.get("/api/rules").get_json()["rules"]

    def test_pinned_rule_listed_first(self):
        self._write_rules([
            {"name": "a", "when": {"manual": True}},
            {"name": "b", "when": {"manual": True}, "pinned": True},
            {"name": "c", "when": {"manual": True}},
        ])
        got = self._listed()
        self.assertEqual([r["name"] for r in got], ["b", "a", "c"])
        self.assertTrue(got[0]["pinned"])
        self.assertFalse(got[1]["pinned"])

    def test_order_is_written_back(self):
        r = self.c.post("/api/rules/order", json={"order": ["c", "a", "b"]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self._names(), ["c", "a", "b"])
        self.assertEqual([x["name"] for x in self._listed()], ["c", "a", "b"])

    def test_partial_order_keeps_others_at_tail(self):
        """页面有筛选时只提交看得见的那几条，别的规则不能被弄丢。"""
        r = self.c.post("/api/rules/order", json={"order": ["c", "a"]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self._names(), ["c", "a", "b"])

    def test_order_applies_pin_flags(self):
        r = self.c.post("/api/rules/order",
                        json={"order": ["b", "a", "c"], "pinned": {"b": True}})
        self.assertEqual(r.status_code, 200)
        self.assertEqual([x["name"] for x in self._listed()], ["b", "a", "c"])
        self.assertTrue(self._rules()[0].get("pinned"))

    def test_order_rejects_unknown_and_bad_body(self):
        self.assertEqual(self.c.post("/api/rules/order",
                                     json={"order": ["a", "nope"]}).status_code, 404)
        self.assertEqual(self.c.post("/api/rules/order", json={"order": []}).status_code, 400)
        self.assertEqual(self.c.post("/api/rules/order", json={}).status_code, 400)
        self.assertEqual(self._names(), ["a", "b", "c"])

    def test_pin_moves_to_front_and_unpin_clears(self):
        r = self.c.post("/api/rules/c/pin", json={"pinned": True})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self._names(), ["c", "a", "b"])
        self.assertTrue(self._rules()[0]["pinned"])

        r = self.c.post("/api/rules/c/pin", json={"pinned": False})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("pinned", self._rules()[0])
        self.assertEqual(self._names(), ["c", "a", "b"])   # 取消置顶落在普通组最前

    def test_pin_requires_flag_and_existing_rule(self):
        self.assertEqual(self.c.post("/api/rules/a/pin", json={}).status_code, 400)
        self.assertEqual(self.c.post("/api/rules/nope/pin",
                                     json={"pinned": True}).status_code, 404)

    def test_edit_keeps_pinned(self):
        """编辑表单不带 pinned，改个提示词不能把置顶顺手取消。"""
        self.c.post("/api/rules/a/pin", json={"pinned": True})
        body = {"name": "a", "when": {"manual": True}, "prompt": "改过的提示词",
                "visibility": "private"}
        r = self.c.put("/api/rules/a", json=body)
        self.assertEqual(r.status_code, 200)
        rule = next(x for x in self._rules() if x["name"] == "a")
        self.assertTrue(rule.get("pinned"))
        self.assertEqual(rule["prompt"], "改过的提示词")

    def test_copy_drops_pinned(self):
        """副本不该跟着置顶窜到最上面。"""
        self.c.post("/api/rules/a/pin", json={"pinned": True})
        r = self.c.post("/api/rules/a/copy", json={"name": "a2"})
        self.assertEqual(r.status_code, 200)
        rule = next(x for x in self._rules() if x["name"] == "a2")
        self.assertNotIn("pinned", rule)


if __name__ == "__main__":
    unittest.main()
