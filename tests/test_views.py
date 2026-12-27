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


class ConnectorSourceTest(unittest.TestCase):
    """看板也能读连接器里的表——聚合口径必须和台账是同一份。"""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="views-conn-"))
        self.calls = []

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def _patch(self, payload=None, boom=None):
        from autoloop import connectors as conn

        def fake_call(cid, name, *args):
            self.calls.append((cid, name) + tuple(args))
            if boom is not None:
                raise boom
            return payload

        self._orig = conn.plugin_call
        conn.plugin_call = fake_call
        self._orig_get = conn.get_connector
        conn.get_connector = lambda cid, with_secret=False: {"id": cid, "name": "飞书表格"}
        return conn

    def _restore(self):
        from autoloop import connectors as conn
        conn.plugin_call = self._orig
        conn.get_connector = self._orig_get

    def test_connector_rows_aggregate_like_matter(self):
        conn = self._patch({"columns": ["类型", "日期", "耗时(分钟)"], "rows": [
            {"id": "r1", "cells": {"类型": "功能", "日期": "2026-11-02", "耗时(分钟)": "30"}},
            {"id": "r2", "cells": {"类型": "修复", "日期": "2026-11-02", "耗时(分钟)": "20"}},
            {"id": "r3", "cells": {"类型": "功能", "日期": "2026-12-01", "耗时(分钟)": "10"}},
        ]})
        try:
            v = views.upsert(home=self.home, view={
                "name": "连接器提交", "source": "connector", "connector": "fc1",
                "kind": "sheet", "table": "需求表", "chart": "bar",
                "agg": "count", "period": "month", "date_field": "日期"})
            self.assertEqual(v["source"], "connector")
            self.assertEqual(v["table"], "需求表")
            payload = views.data(home=self.home, vid=v["id"])
        finally:
            self._restore()
        self.assertEqual(payload["total"], 3)
        self.assertEqual([p["key"] for p in payload["points"]], ["2026-11", "2026-12"])
        self.assertEqual(payload["view"]["connector"], "fc1")
        self.assertIn("飞书表格", payload["source_label"])
        self.assertIn("需求表", payload["source_label"])
        # 传下去的确实是连接器 id / kind / 表名 / 取行上限
        self.assertEqual(self.calls[0][:4], ("fc1", "rows", "sheet", "需求表"))

    def test_connector_needs_id_and_table(self):
        with self.assertRaises(views.ViewError):
            views.upsert(home=self.home, view={
                "name": "x", "source": "connector", "table": "需求表"})
        with self.assertRaises(views.ViewError):
            views.upsert(home=self.home, view={
                "name": "x", "source": "connector", "connector": "fc1"})

    def test_connector_failure_becomes_readable_error(self):
        from autoloop import connectors as conn

        boom = conn.ConnectorError("connector_unreachable", "连不上飞书",
                                   "检查网络或 token", 502)
        self._patch(boom=boom)
        try:
            v = views.upsert(home=self.home, view={
                "name": "x", "source": "connector", "connector": "fc1",
                "table": "需求表", "date_field": "日期"})
            with self.assertRaises(views.ViewError) as ctx:
                views.data(home=self.home, vid=v["id"])
        finally:
            self._restore()
        self.assertIn("连不上飞书", str(ctx.exception))
        self.assertIn("token", ctx.exception.hint)

    def test_empty_table_is_reported(self):
        self._patch({"columns": ["日期"], "rows": []})
        try:
            v = views.upsert(home=self.home, view={
                "name": "x", "source": "connector", "connector": "fc1",
                "table": "需求表", "date_field": "日期"})
            with self.assertRaises(views.ViewError) as ctx:
                views.data(home=self.home, vid=v["id"])
        finally:
            self._restore()
        self.assertIn("空", str(ctx.exception))

    def test_unknown_source_is_rejected(self):
        with self.assertRaises(views.ViewError):
            views.upsert(home=self.home, view={"name": "x", "source": "sql"})


if __name__ == "__main__":
    unittest.main()
