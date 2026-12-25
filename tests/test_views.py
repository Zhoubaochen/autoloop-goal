"""看板：存视图定义、现取数。

守四件事：定义不合法要拦住、取数走台账的真实聚合、表/列不在了要报清楚、
改一张看板不许把 created 覆盖掉。
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from autoloop.factory import matters, views  # noqa: E402


FIELDS = [
    {"name": "类型", "type": "enum", "enum": ["功能", "修复", "下线"], "required": True},
    {"name": "日期", "type": "datetime", "required": True},
    {"name": "耗时(分钟)", "type": "number"},
]


class ViewTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="views-test-"))
        matters.register(home=self.home, matter="git提交", fields=FIELDS)
        for day, kind in (("2026-11-02", "功能"), ("2026-11-02", "修复"),
                          ("2026-11-05", "功能"), ("2026-12-01", "下线")):
            matters.append(home=self.home, matter="git提交",
                           values={"类型": kind, "日期": day, "耗时(分钟)": "30"})

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    # ---- 定义 ----

    def test_save_writes_file_and_normalizes(self):
        got = views.upsert(home=self.home, view={
            "name": "提交节奏", "matter": "git提交", "chart": "bar",
            "agg": "count", "period": "month",
        })
        self.assertTrue(got["id"].startswith("v_"))
        self.assertEqual(got["source"], "matter")
        self.assertEqual(got["project"], "")
        path = self.home / "views.json"
        self.assertTrue(path.is_file())
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(len(raw["views"]), 1)
        self.assertEqual(raw["views"][0]["name"], "提交节奏")

    def test_missing_name_or_matter_is_rejected(self):
        with self.assertRaises(views.ViewError):
            views.upsert(home=self.home, view={"matter": "git提交"})
        with self.assertRaises(views.ViewError):
            views.upsert(home=self.home, view={"name": "x"})

    def test_unknown_chart_and_agg_are_rejected(self):
        with self.assertRaises(views.ViewError):
            views.upsert(home=self.home, view={
                "name": "x", "matter": "git提交", "chart": "radar"})
        with self.assertRaises(views.ViewError):
            views.upsert(home=self.home, view={
                "name": "x", "matter": "git提交", "agg": "median"})

    def test_ratio_needs_field_and_truthy(self):
        with self.assertRaises(views.ViewError):
            views.upsert(home=self.home, view={
                "name": "x", "matter": "git提交", "agg": "ratio"})
        got = views.upsert(home=self.home, view={
            "name": "功能占比", "matter": "git提交", "chart": "kpi",
            "agg": "ratio", "field": "类型", "truthy": "功能"})
        self.assertEqual(got["truthy"], "功能")

    def test_group_by_with_line_is_rejected(self):
        with self.assertRaises(views.ViewError):
            views.upsert(home=self.home, view={
                "name": "x", "matter": "git提交", "chart": "line", "group_by": "类型"})

    def test_update_keeps_created_and_rejects_unknown_id(self):
        first = views.upsert(home=self.home, view={
            "name": "提交节奏", "matter": "git提交", "chart": "bar"})
        second = views.upsert(home=self.home, view={
            "id": first["id"], "name": "提交节奏(改)", "matter": "git提交", "chart": "line"})
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["created"], first["created"])
        self.assertEqual(second["name"], "提交节奏(改)")
        self.assertEqual(len(views.list_views(home=self.home)), 1)
        with self.assertRaises(views.ViewError):
            views.upsert(home=self.home, view={
                "id": "v_nope", "name": "x", "matter": "git提交"})

    def test_list_filters_by_project(self):
        views.upsert(home=self.home, view={
            "name": "A", "matter": "git提交", "project": "p1"})
        views.upsert(home=self.home, view={
            "name": "B", "matter": "git提交", "project": "p2"})
        self.assertEqual(len(views.list_views(home=self.home)), 2)
        self.assertEqual(len(views.list_views(home=self.home, project="p1")), 1)

    def test_delete(self):
        got = views.upsert(home=self.home, view={"name": "x", "matter": "git提交"})
        self.assertTrue(views.delete(home=self.home, vid=got["id"]))
        self.assertFalse(views.delete(home=self.home, vid=got["id"]))
        self.assertEqual(views.list_views(home=self.home), [])

    # ---- 取数 ----

    def test_data_counts_by_month(self):
        got = views.upsert(home=self.home, view={
            "name": "提交节奏", "matter": "git提交", "chart": "bar",
            "agg": "count", "period": "month"})
        payload = views.data(home=self.home, vid=got["id"])
        points = {p["key"]: p["value"] for p in payload["points"]}
        self.assertEqual(points.get("2026-11"), 3)
        self.assertEqual(points.get("2026-12"), 1)
        self.assertEqual(payload["total"], 4)
        self.assertEqual(payload["chart"], "bar")
        self.assertTrue(payload["as_of"])

    def test_data_groups_by_enum(self):
        got = views.upsert(home=self.home, view={
            "name": "类型构成", "matter": "git提交", "chart": "pie",
            "agg": "count", "group_by": "类型"})
        payload = views.data(home=self.home, vid=got["id"])
        pairs = [(p["key"], p["value"]) for p in payload["points"]]
        self.assertEqual(pairs[0], ("功能", 2))  # 构成看大头，多的在前
        self.assertIn(("修复", 1), pairs)

    def test_data_kpi_ratio_latest(self):
        got = views.upsert(home=self.home, view={
            "name": "功能占比", "matter": "git提交", "chart": "kpi",
            "agg": "ratio", "field": "类型", "truthy": "功能",
            "period": "month", "date_field": "日期"})
        payload = views.data(home=self.home, vid=got["id"])
        self.assertEqual(payload["unit"], "%")
        # 12 月只有 1 条「下线」，命中 0 条 → 最新一期是 0.0，不能是 None
        self.assertEqual(payload["total"], 0.0)

    def test_data_unknown_matter_raises_with_hint(self):
        got = views.upsert(home=self.home, view={"name": "x", "matter": "没有这张表"})
        with self.assertRaises(views.ViewError) as ctx:
            views.data(home=self.home, vid=got["id"])
        self.assertIn("没有这张表", str(ctx.exception))

    def test_data_unknown_column_raises(self):
        got = views.upsert(home=self.home, view={
            "name": "x", "matter": "git提交", "chart": "pie", "group_by": "不存在的列"})
        with self.assertRaises(views.ViewError) as ctx:
            views.data(home=self.home, vid=got["id"])
        self.assertIn("不存在的列", str(ctx.exception))

    def test_broken_file_is_reported_not_swallowed(self):
        (self.home / "views.json").write_text("{ 坏掉的 json", encoding="utf-8")
        with self.assertRaises(views.ViewError):
            views.list_views(home=self.home)


if __name__ == "__main__":
    unittest.main()
