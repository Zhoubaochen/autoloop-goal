"""看板接口：HTTP 这一层别把错误码和字段弄丢。

核心是这三条：建完能列出来、data 返回真数据、定义不合法是 400 而不是 500。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from autoloop.config import Config  # noqa: E402
from autoloop.factory import matters  # noqa: E402
from autoloop.kernel import Kernel  # noqa: E402
from autoloop.sources.http import HttpSource  # noqa: E402
from autoloop.store import Store  # noqa: E402
from autoloop.webapp import create_app  # noqa: E402

FIELDS = [
    {"name": "类型", "type": "enum", "enum": ["功能", "修复"], "required": True},
    {"name": "日期", "type": "datetime", "required": True},
]


class ViewsApiTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp()) / "home"
        self.home.mkdir()
        (self.home / "config.json").write_text(json.dumps({
            "agents": {}, "channels": {}, "notify": [],
            "hub": {"host": "127.0.0.1", "port": 4198},
        }), encoding="utf-8")

        old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        self.addCleanup(self._restore, old)

        matters.register(home=self.home, matter="git提交", fields=FIELDS)
        for day, kind in (("2026-12-01", "功能"), ("2026-12-02", "功能"),
                          ("2026-12-03", "修复")):
            matters.append(home=self.home, matter="git提交",
                           values={"类型": kind, "日期": day})

        config = Config.load(self.home / "config.json")
        self.kernel = Kernel(config, Store(self.home / "autoloop.db"))
        self.source = HttpSource(self.kernel, config, {})
        self.c = create_app(self.source).test_client()

    def _restore(self, old):
        if old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = old
        shutil.rmtree(self.home.parent, ignore_errors=True)

    def _make(self, **over):
        body = {"name": "提交节奏", "matter": "git提交", "chart": "bar",
                "agg": "count", "period": "day"}
        body.update(over)
        return self.c.post("/factory/api/views", json=body)

    def test_create_list_and_data(self):
        r = self._make(project="p1")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        view = r.get_json()["view"]
        self.assertTrue(view["id"].startswith("v_"))

        lst = self.c.get("/factory/api/views?project=p1").get_json()
        self.assertEqual(len(lst["views"]), 1)
        self.assertEqual(lst["views"][0]["name"], "提交节奏")

        data = self.c.get(f"/factory/api/views/{view['id']}/data").get_json()
        self.assertEqual(data["chart"], "bar")
        self.assertEqual(data["total"], 3)
        self.assertEqual({p["key"]: p["value"] for p in data["points"]},
                         {"2026-12-01": 1, "2026-12-02": 1, "2026-12-03": 1})
        self.assertTrue(data["as_of"])

    def test_list_filtered_by_other_project_is_empty(self):
        self._make(project="p1")
        self.assertEqual(self.c.get("/factory/api/views?project=p2").get_json()["views"], [])

    def test_invalid_definition_is_400(self):
        r = self._make(chart="radar")
        self.assertEqual(r.status_code, 400)
        body = r.get_json()
        self.assertIn("radar", json.dumps(body, ensure_ascii=False))
        self.assertTrue(body.get("hint"))

    def test_unknown_matter_is_400_with_hint(self):
        r = self._make(matter="没有这张表")
        self.assertEqual(r.status_code, 200)
        vid = r.get_json()["view"]["id"]
        d = self.c.get(f"/factory/api/views/{vid}/data")
        self.assertEqual(d.status_code, 400)
        self.assertIn("没有这张表", d.get_json()["error"])

    def test_grouped_note_is_one_sentence(self):
        """note 是一句话，不是逐字的字符数组——前端要直接显示它。"""
        vid = self._make(chart="pie", group_by="类型").get_json()["view"]["id"]
        data = self.c.get(f"/factory/api/views/{vid}/data").get_json()
        self.assertIsInstance(data["note"], str)
        self.assertIn("类型", data["note"])
        self.assertEqual([p["key"] for p in data["points"]], ["功能", "修复"])

    def test_delete(self):
        vid = self._make().get_json()["view"]["id"]
        self.assertEqual(self.c.delete(f"/factory/api/views/{vid}").status_code, 200)
        self.assertEqual(self.c.delete(f"/factory/api/views/{vid}").status_code, 404)

    def test_bad_json_body_is_400(self):
        r = self.c.post("/factory/api/views", data="not json",
                        content_type="application/json")
        self.assertEqual(r.status_code, 400)


if __name__ == "__main__":
    unittest.main()
