"""MCP 侧的看板工具：agent 用几句话就能钉一张看板，不用画图。

守四件事：
- view_save 存下来的是「要什么视图」，不是一张画好的图；
- 存完立刻取一次数，列名写错当场就能在返回值里看到，而不是等用户打开才发现；
- 项目维度能隔离（钉在 A 项目的看板不会跑到 B 项目）；
- view_list / view_delete 只动看板，不动台账数据。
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
MCP = ROOT / "tools" / "mcp"
if str(MCP) not in sys.path:
    sys.path.insert(0, str(MCP))

from autoloop.factory import matters  # noqa: E402
import excel_server  # noqa: E402


FIELDS = [
    {"name": "日期", "type": "datetime", "required": True},
    {"name": "级别", "type": "enum", "enum": ["高", "中"], "required": True},
    {"name": "耗时(分钟)", "type": "number"},
]

ROWS = [
    ("2026-12-01", "高", "30"),
    ("2026-12-03", "中", "20"),
    ("2026-12-20", "高", "50"),
]


class ViewMcpTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="views-mcp-"))
        self._old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        matters.register(matter="告警", fields=FIELDS)
        for day, level, cost in ROWS:
            matters.append(matter="告警", values={"日期": day, "级别": level, "耗时(分钟)": cost})

    def tearDown(self):
        if self._old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old
        shutil.rmtree(self.home, ignore_errors=True)

    def call(self, tool, **args):
        return json.loads(excel_server.call(tool, args))

    def test_tools_are_declared(self):
        names = {t["name"] for t in excel_server.TOOLS}
        self.assertTrue({"view_list", "view_save", "view_delete"} <= names)

    def test_save_stores_definition_and_probes_data(self):
        got = self.call("view_save", name="告警按月", matter="告警", chart="line",
                        agg="count", period="month", project="p_a")
        self.assertTrue(got["ok"], got)
        self.assertEqual(got["view"]["chart"], "line")
        self.assertEqual(got["view"]["project"], "p_a")
        self.assertIn("1 个数据点，合计 3", got["probe"])
        # 存的是定义，不是数据：文件里不该出现具体数值数组
        raw = json.loads((self.home / "views.json").read_text(encoding="utf-8"))
        self.assertEqual(len(raw["views"]), 1)
        self.assertNotIn("points", raw["views"][0])

    def test_bad_column_is_reported_not_silent(self):
        got = self.call("view_save", name="坏列", matter="告警", chart="bar",
                        agg="sum", field="不存在的列")
        self.assertFalse(got["ok"])
        self.assertTrue(got["warn"])
        self.assertIn("取不到数", got["message"])

    def test_project_scoped_list(self):
        self.call("view_save", name="A 的图", matter="告警", chart="pie",
                  group_by="级别", project="p_a")
        self.call("view_save", name="B 的图", matter="告警", chart="kpi", project="p_b")
        self.assertEqual(self.call("view_list", project="p_a")["count"], 1)
        self.assertEqual(self.call("view_list")["count"], 2)

    def test_list_with_data_returns_points(self):
        vid = self.call("view_save", name="构成", matter="告警", chart="pie",
                        group_by="级别")["view"]["id"]
        got = self.call("view_list", with_data=True)
        item = got["views"][0]
        self.assertEqual(item["view"]["id"], vid)
        self.assertEqual(len(item["points"]), 2)
        # 分组取数失败时也要把原因带回来，不能假装是空图
        matters.set_fields(matter="告警", fields=[f for f in FIELDS if f["name"] != "级别"], drop=["级别"])
        broken = self.call("view_list", with_data=True)["views"][0]
        self.assertIn("error", broken)
        self.assertTrue(broken["hint"])

    def test_update_keeps_created(self):
        first = self.call("view_save", name="原标题", matter="告警", chart="bar")["view"]
        again = self.call("view_save", id=first["id"], name="新标题", matter="告警", chart="line")["view"]
        self.assertEqual(again["id"], first["id"])
        self.assertEqual(again["created"], first["created"])
        self.assertEqual(again["name"], "新标题")

    def test_delete_touches_only_views(self):
        vid = self.call("view_save", name="要删的", matter="告警", chart="bar")["view"]["id"]
        self.assertTrue(self.call("view_delete", id=vid)["ok"])
        self.assertEqual(self.call("view_list")["count"], 0)
        with self.assertRaises(ValueError):
            excel_server.call("view_delete", {"id": vid})
        self.assertEqual(len(matters.rows(matter="告警", limit=10)["rows"]), 3)


if __name__ == "__main__":
    unittest.main()
