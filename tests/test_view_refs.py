"""看板引用：会话里 @ 一张看板，Agent 得知道改哪张、现在怎么配的。

守四件事：按 id 能找到、按名字能找到、只传 id + 一个字段不许把其它字段清空、
@ 的写法能从一句话里准确抠出来（名字里的空格和后面的标点不能算进名字）。
"""
from __future__ import annotations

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
    {"name": "类型", "type": "enum", "enum": ["功能", "修复"], "required": True},
    {"name": "日期", "type": "datetime", "required": True},
]


class ViewRefTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="viewref-test-"))
        matters.register(home=self.home, matter="git提交", fields=FIELDS)
        self.a = views.upsert(home=self.home, view={
            "name": "提交节奏", "project": "autoloop-ui", "matter": "git提交",
            "chart": "bar", "agg": "count", "period": "week",
        })
        self.b = views.upsert(home=self.home, view={
            "name": "提交类型构成", "project": "autoloop-ui", "matter": "git提交",
            "chart": "pie", "group_by": "类型",
        })
        self.other = views.upsert(home=self.home, view={
            "name": "提交节奏", "project": "demo-release", "matter": "git提交",
            "chart": "line", "agg": "count", "period": "day",
        })

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    # ---- find ----

    def test_find_by_id_and_by_name(self):
        self.assertEqual(views.find("autoloop-ui", self.a["id"], self.home)["chart"], "bar")
        got = views.find("autoloop-ui", "提交类型构成", self.home)
        self.assertEqual(got["id"], self.b["id"])

    def test_find_is_scoped_to_project(self):
        # 同名看板分属两个项目，取到的必须是这个项目的
        got = views.find("demo-release", "提交节奏", self.home)
        self.assertEqual(got["id"], self.other["id"])
        self.assertIsNone(views.find("没这个项目", "提交节奏", self.home))

    def test_find_unknown_is_none_not_raise(self):
        self.assertIsNone(views.find("autoloop-ui", "不存在的看板", self.home))
        self.assertIsNone(views.find("autoloop-ui", "", self.home))

    # ---- 局部更新 ----

    def test_upsert_with_id_only_updates_given_fields(self):
        got = views.upsert(home=self.home, view={"id": self.a["id"], "chart": "line"})
        self.assertEqual(got["chart"], "line")
        # 没传的字段沿用原值，不能因为「这次没说数据源」就清空
        self.assertEqual(got["matter"], "git提交")
        self.assertEqual(got["period"], "week")
        self.assertEqual(got["agg"], "count")
        self.assertEqual(got["name"], "提交节奏")
        self.assertEqual(got["created"], self.a["created"])

    def test_upsert_explicit_empty_clears_field(self):
        # 可选字段传空串就是清掉；period 这种必填枚举传空会回落 month（看板必须有个周期）
        got = views.upsert(home=self.home, view={"id": self.b["id"], "group_by": ""})
        self.assertEqual(got["group_by"], "")
        self.assertEqual(got["chart"], "pie")
        self.assertEqual(got["matter"], "git提交")
        got2 = views.upsert(home=self.home, view={"id": self.a["id"], "period": ""})
        self.assertEqual(got2["period"], "month")

    # ---- ref_lines ----

    def test_ref_lines_expands_by_name(self):
        lines = views.ref_lines("把 @项目:autoloop-ui:v:提交节奏 改成折线", self.home)
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertIn(self.a["id"], line)
        self.assertIn("git提交", line)
        self.assertIn("chart=bar", line)
        self.assertIn("period=week", line)
        self.assertIn("只传要改的字段", line)

    def test_ref_lines_expands_by_id(self):
        lines = views.ref_lines("@项目:autoloop-ui:v:" + self.b["id"], self.home)
        self.assertEqual(len(lines), 1)
        self.assertIn("按「类型」分组", lines[0])

    def test_ref_lines_stops_at_punctuation(self):
        # 名字后面紧跟逗号：逗号不能进名字，否则就找不到这张看板了
        lines = views.ref_lines("@项目:autoloop-ui:v:提交节奏，把周期改成月", self.home)
        self.assertEqual(len(lines), 1)
        self.assertIn(self.a["id"], lines[0])

    def test_ref_lines_dedupes_and_skips_unknown(self):
        text = "@项目:autoloop-ui:v:提交节奏 再看 @项目:autoloop-ui:v:提交节奏 和 @项目:autoloop-ui:v:没有这张"
        lines = views.ref_lines(text, self.home)
        self.assertEqual(len(lines), 1)

    def test_ref_lines_ignores_plain_text(self):
        self.assertEqual(views.ref_lines("普通一句话，没有引用", self.home), [])
        self.assertEqual(views.ref_lines("", self.home), [])


if __name__ == "__main__":
    unittest.main()
