"""事项台账：一句话 → 一条记录 → 一张表。

守四件事：建表建得对、必填缺了要拦住、重复提交不写第二行、表头被改坏不许错列写。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from autoloop.factory import matters  # noqa: E402


FIELDS = [
    {"name": "告警等级", "type": "enum", "enum": ["1", "2", "3", "4"], "required": True},
    {"name": "内容", "type": "text", "required": True},
    {"name": "时间", "type": "datetime"},
    {"name": "处理人", "type": "person"},
]


class MatterTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="matter-test-"))
        self.item = matters.register(home=self.home, matter="告警", fields=FIELDS,
                                     aliases=["报警", "alarm"])

    def tearDown(self):
        import shutil
        shutil.rmtree(self.home, ignore_errors=True)

    def test_register_creates_sheet_with_header(self):
        path = Path(self.item["sheet"])
        self.assertTrue(path.is_file(), "登记后应该有一张表")
        from openpyxl import load_workbook
        ws = load_workbook(path).active
        header = [c.value for c in ws[1]]
        self.assertEqual(header, ["序号", "告警等级", "内容", "时间", "处理人",
                                  "额外字段", "记录时间", "幂等键"])

    def test_append_writes_row_and_keeps_extra(self):
        got = matters.append(home=self.home, matter="报警",
                             values={"告警等级": "2", "内容": "磁盘 92%", "主机": "app-03"})
        self.assertTrue(got["ok"])
        self.assertFalse(got["duplicate"])
        self.assertEqual(got["row"], 2)
        self.assertEqual(got["extra"], {"主机": "app-03"})
        rows = matters.rows(home=self.home, matter="告警")["rows"]
        self.assertEqual(rows[0]["告警等级"], "2")
        self.assertEqual(rows[0]["序号"], 1)

    def test_duplicate_is_skipped(self):
        values = {"告警等级": "3", "内容": "CPU 打满"}
        first = matters.append(home=self.home, matter="告警", values=values)
        second = matters.append(home=self.home, matter="告警", values=values)
        self.assertFalse(first["duplicate"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(len(matters.rows(home=self.home, matter="告警")["rows"]), 1)

    def test_missing_required_is_blocked_with_field_name(self):
        with self.assertRaises(matters.MatterError) as ctx:
            matters.append(home=self.home, matter="告警", values={"告警等级": "1"})
        self.assertIn("内容", str(ctx.exception))

    def test_unknown_matter_is_blocked(self):
        with self.assertRaises(matters.MatterError) as ctx:
            matters.append(home=self.home, matter="上线", values={"产品": "x"})
        self.assertIn("没登记过", str(ctx.exception))

    def test_header_drift_is_blocked(self):
        from openpyxl import load_workbook
        path = Path(self.item["sheet"])
        wb = load_workbook(path)
        ws = wb.active
        ws.cell(row=1, column=2, value="等级")      # 有人手改了表头
        wb.save(path)
        with self.assertRaises(matters.MatterError) as ctx:
            matters.append(home=self.home, matter="告警",
                           values={"告警等级": "2", "内容": "x"})
        self.assertIn("告警等级", str(ctx.exception))

    def test_delete_row(self):
        matters.append(home=self.home, matter="告警",
                       values={"告警等级": "2", "内容": "待删除"})
        matters.delete_row(home=self.home, matter="告警", row=2)
        self.assertEqual(matters.rows(home=self.home, matter="告警")["total"], 0)

    def test_number_is_coerced(self):
        item = matters.register(home=self.home, matter="巡检",
                                fields=[{"name": "台数", "type": "number", "required": True}])
        self.assertTrue(Path(item["sheet"]).is_file())
        got = matters.append(home=self.home, matter="巡检", values={"台数": "12"})
        self.assertEqual(got["values"]["台数"], 12)

    def test_match_prefers_alias(self):
        self.assertEqual(matters.match(home=self.home, text="收到 alarm 报警")["matter"], "告警")
        self.assertIsNone(matters.match(home=self.home, text="今天上线了对话功能"))

    def test_adopt_existing_sheet_header(self):
        from openpyxl import Workbook
        path = self.home / "已有表.xlsx"
        wb = Workbook()
        ws = wb.active
        ws.append(["产品", "内容", "日期"])
        for i in range(3):
            ws.append([f"产品{i}", f"内容{i}", "2026-12-25"])
        wb.save(path)
        item = matters.register(home=self.home, matter="上线", sheet=str(path))
        names = [f["name"] for f in item["fields"]]
        self.assertEqual(names, ["产品", "内容", "日期"])
        self.assertEqual(item["fields"][2]["type"], "datetime")


class DraftTest(unittest.TestCase):
    """写前批准：Agent 写的行先冻成草案，人改完点批准才真的落进 Excel。

    守四件事：草案阶段表里不能多出这一行、草案本身要合法（必填缺了当场拦）、
    批准按人改过的值写、退回之后表从头到尾没被碰过。
    """

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="matter-draft-"))
        matters.register(home=self.home, matter="告警", fields=FIELDS)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.home, ignore_errors=True)

    def test_draft_does_not_touch_sheet(self):
        d = matters.save_draft(home=self.home, matter="告警",
                               values={"告警等级": "2", "内容": "磁盘 92%"})
        self.assertTrue(d["draft_id"])
        self.assertEqual(d["values"]["告警等级"], "2")
        self.assertEqual(matters.rows(home=self.home, matter="告警")["total"], 0)
        self.assertEqual(len(list(matters.drafts_dir(self.home).glob("*.json"))), 1)

    def test_draft_is_validated_like_a_real_write(self):
        with self.assertRaises(matters.MatterError) as ctx:
            matters.save_draft(home=self.home, matter="告警", values={"告警等级": "2"})
        self.assertIn("内容", str(ctx.exception))
        with self.assertRaises(matters.MatterError):
            matters.save_draft(home=self.home, matter="告警",
                               values={"告警等级": "9", "内容": "越界选项"})
        self.assertEqual(len(matters.list_drafts(home=self.home)), 0, "没通过的草案不该留在池子里")

    def test_commit_uses_edited_values(self):
        d = matters.save_draft(home=self.home, matter="告警",
                               values={"告警等级": "3", "内容": "Agent 写的原文"})
        got = matters.commit_draft(home=self.home, draft_id=d["draft_id"],
                                   values={"告警等级": "2", "内容": "人改过的话"},
                                   by="张三")
        self.assertEqual(got["row"], 2)
        self.assertEqual(got["approved_by"], "张三")
        rows = matters.rows(home=self.home, matter="告警")["rows"]
        self.assertEqual(rows[0]["内容"], "人改过的话")
        self.assertEqual(rows[0]["告警等级"], "2")
        self.assertEqual(len(matters.list_drafts(home=self.home)), 0, "批过的草案要清掉")

    def test_drop_never_writes(self):
        d = matters.save_draft(home=self.home, matter="告警",
                               values={"告警等级": "1", "内容": "不要这条"})
        self.assertTrue(matters.drop_draft(home=self.home, draft_id=d["draft_id"]))
        self.assertEqual(matters.rows(home=self.home, matter="告警")["total"], 0)
        self.assertEqual(matters.list_drafts(home=self.home), [])
        with self.assertRaises(matters.MatterError):
            matters.commit_draft(home=self.home, draft_id=d["draft_id"])

    def test_draft_without_chat_is_hidden_from_conversations(self):
        """没有归属会话的草案不进任何会话，否则每段会话都多一张跟它无关的卡。"""
        matters.save_draft(home=self.home, matter="告警",
                           values={"告警等级": "2", "内容": "没归属"})
        self.assertEqual(matters.list_drafts(home=self.home, chat="chatA"), [])
        self.assertEqual(len(matters.list_drafts(home=self.home)), 1)

    def test_draft_carries_chat_for_the_right_conversation(self):
        matters.save_draft(home=self.home, matter="告警",
                           values={"告警等级": "2", "内容": "给 A 会话"},
                           chat="chatA")
        matters.save_draft(home=self.home, matter="告警",
                           values={"告警等级": "2", "内容": "给 B 会话"},
                           chat="chatB")
        self.assertEqual(len(matters.list_drafts(home=self.home, chat="chatA")), 1)
        self.assertEqual(matters.list_drafts(home=self.home, chat="chatA")[0]["values"]["内容"],
                         "给 A 会话")

    def test_duplicate_draft_is_not_created(self):
        vals = {"告警等级": "2", "内容": "同一条"}
        matters.append(home=self.home, matter="告警", values=vals)
        got = matters.save_draft(home=self.home, matter="告警", values=vals)
        self.assertTrue(got["duplicate"])
        self.assertFalse(got.get("draft_id"))
        self.assertEqual(matters.list_drafts(home=self.home), [], "已经有的就不该再攒一份草案")


class McpDispatchTest(unittest.TestCase):
    """MCP server 的四个 matter_* 工具要真的通到同一个模块。"""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="matter-mcp-"))
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        sys.path.insert(0, str(ROOT / "tools" / "mcp"))
        import importlib
        self.server = importlib.import_module("excel_server")
        importlib.reload(self.server)             # repo 路径随测试环境重算

    def tearDown(self):
        os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        import shutil
        shutil.rmtree(self.home, ignore_errors=True)

    def test_tools_are_listed(self):
        names = [t["name"] for t in self.server.TOOLS]
        for need in ("matter_list", "matter_register", "matter_append", "matter_rows"):
            self.assertIn(need, names)

    def test_register_append_list_round_trip(self):
        got = json.loads(self.server.call("matter_register", {
            "matter": "上线", "aliases": ["发布"],
            "fields": [{"name": "产品", "type": "text", "required": True},
                       {"name": "内容", "type": "text", "required": True}],
        }))
        self.assertTrue(got["ok"])
        wrote = json.loads(self.server.call("matter_append", {
            "matter": "发布", "values": {"产品": "x", "内容": "对话功能"},
        }))
        self.assertTrue(wrote["draft"])
        matters.commit_draft(home=Path(os.environ["AGENT_AUTOLOOP_HOME"]),
                             draft_id=wrote["draft_id"])
        listed = json.loads(self.server.call("matter_list", {"match": "发布上线", "with_rows": True}))
        self.assertEqual(listed["matched"], "上线")
        self.assertEqual(listed["matters"][0]["rows"], 1)

    def test_mcp_append_defaults_to_draft(self):
        """工具默认不落表：Agent 写台账要先成人看的草案，不传 approve 就不许写进去。"""
        self.server.call("matter_register", {
            "matter": "上线",
            "fields": [{"name": "内容", "type": "text", "required": True}],
        })
        got = json.loads(self.server.call("matter_append", {
            "matter": "上线", "values": {"内容": "待批准的一条"},
        }))
        self.assertTrue(got["draft"])
        self.assertTrue(got["draft_id"])
        self.assertNotIn("row", got)
        self.assertEqual(matters.rows(home=self.home, matter="上线")["total"], 0,
                         "草案阶段表里不该有这一行")
        # 人批准后才真写
        done = matters.commit_draft(home=self.home, draft_id=got["draft_id"])
        self.assertEqual(done["row"], 2)
        self.assertEqual(matters.rows(home=self.home, matter="上线")["total"], 1)


class BookAndSheetTest(unittest.TestCase):
    """一个工作簿多 sheet：同类事才共用一张表，不同事不能挤在一个 sheet 里。"""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="matter-book-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.home, ignore_errors=True)

    def test_same_book_two_sheets(self):
        a = matters.register(home=self.home, matter="告警", book="运维台账", fields=FIELDS)
        b = matters.register(home=self.home, matter="巡检", book="运维台账",
                             fields=[{"name": "结果", "type": "text"}])
        self.assertEqual(a["sheet"], b["sheet"], "同分册应该落同一个工作簿")
        self.assertNotEqual(a["sheet_name"], b["sheet_name"], "两类事必须各用一个 sheet")
        from openpyxl import load_workbook
        wb = load_workbook(a["sheet"])
        self.assertEqual(sorted(wb.sheetnames), sorted([a["sheet_name"], b["sheet_name"]]))
        # 写进去互不干扰：各自 sheet 的行数独立增长
        matters.append(home=self.home, matter="告警", values={"告警等级": "2", "内容": "x"})
        self.assertEqual(matters.rows(home=self.home, matter="告警")["total"], 1)
        self.assertEqual(matters.rows(home=self.home, matter="巡检")["total"], 0)

    def test_default_book_groups_by_domain(self):
        self.assertEqual(matters.default_book("告警"), "运维台账")
        self.assertEqual(matters.default_book("上线"), "交付台账")
        self.assertEqual(matters.default_book("别的什么"), "事项台账")

    def test_sheet_missing_after_file_exists_is_recreated(self):
        """文件在、sheet 被人删了：只补一张 sheet，不许回退到 active 上乱写。"""
        item = matters.register(home=self.home, matter="告警", fields=FIELDS)
        from openpyxl import load_workbook
        wb = load_workbook(item["sheet"])
        wb.remove(wb[item["sheet_name"]])
        wb.create_sheet("无关表")
        wb.save(item["sheet"])
        got = matters.append(home=self.home, matter="告警",
                             values={"告警等级": "1", "内容": "补回来"})
        self.assertEqual(got["sheet_name"], item["sheet_name"])
        wb2 = load_workbook(item["sheet"])
        self.assertIn("无关表", wb2.sheetnames)
        self.assertIsNone(wb2["无关表"]["A1"].value, "不能写到别的 sheet 上")
        self.assertEqual(wb2[item["sheet_name"]].max_row, 2, "该写回自己那张 sheet")


class SetFieldsTest(unittest.TestCase):
    """改表头：加列不丢历史、改名当停用、真删要备份。"""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="matter-fields-"))
        self.item = matters.register(home=self.home, matter="告警", fields=FIELDS)
        matters.append(home=self.home, matter="告警",
                       values={"告警等级": "2", "内容": "老数据", "处理人": "张三"})

    def tearDown(self):
        import shutil
        shutil.rmtree(self.home, ignore_errors=True)

    def test_add_field_keeps_history_and_inserts_before_extra(self):
        got = matters.set_fields(home=self.home, matter="告警", fields=FIELDS + [
            {"name": "来源系统", "type": "text"}])
        self.assertEqual(got["added"], ["来源系统"])
        from openpyxl import load_workbook
        ws = load_workbook(self.item["sheet"])[self.item["sheet_name"]]
        header = [c.value for c in ws[1]]
        self.assertLess(header.index("来源系统"), header.index("额外字段"))
        self.assertEqual(ws.cell(row=2, column=header.index("来源系统") + 1).value, None)
        self.assertEqual(ws.cell(row=2, column=header.index("内容") + 1).value, "老数据")
        # 新字段能直接写
        matters.append(home=self.home, matter="告警",
                       values={"告警等级": "3", "内容": "新", "来源系统": "zabbix"})

    def test_removed_field_is_disabled_not_dropped(self):
        got = matters.set_fields(home=self.home, matter="告警",
                                 fields=[f for f in FIELDS if f["name"] != "处理人"])
        self.assertEqual(got["disabled"], ["处理人"])
        self.assertEqual(got["dropped"], [])
        from openpyxl import load_workbook
        ws = load_workbook(self.item["sheet"])[self.item["sheet_name"]]
        self.assertIn("处理人", [c.value for c in ws[1]], "停用不该动表里的列")
        self.assertEqual(ws.cell(row=2, column=5).value, "张三", "老数据要留着")

    def test_drop_column_backs_up_first(self):
        got = matters.set_fields(home=self.home, matter="告警",
                                 fields=[f for f in FIELDS if f["name"] != "处理人"],
                                 drop=["处理人"])
        self.assertEqual(got["dropped"], ["处理人"])
        from openpyxl import load_workbook
        ws = load_workbook(self.item["sheet"])[self.item["sheet_name"]]
        self.assertNotIn("处理人", [c.value for c in ws[1]])
        backups = list((Path(self.item["sheet"]).parent / ".backup").glob("*.xlsx"))
        self.assertTrue(backups, "删列前必须留一份备份")

    def test_drop_only_needs_no_full_field_list(self):
        """只删一列不必列全量字段：别的字段不该被当成「移除」而停用。"""
        got = matters.set_fields(home=self.home, matter="告警", drop=["处理人"])
        self.assertEqual(got["dropped"], ["处理人"])
        self.assertEqual(got["disabled"], [])
        alive = {f["name"] for f in got["fields"] if f.get("enabled") is not False}
        self.assertEqual(alive, {f["name"] for f in FIELDS if f["name"] != "处理人"})

    def test_drop_only_keeps_previously_disabled_off(self):
        """以前停用的列，不能因为「删另一列」被顺手重新打开。"""
        matters.set_fields(home=self.home, matter="告警",
                           fields=[f for f in FIELDS if f["name"] != "内容"])
        got = matters.set_fields(home=self.home, matter="告警", drop=["处理人"])
        alive = {f["name"] for f in got["fields"] if f.get("enabled") is not False}
        self.assertNotIn("内容", alive)
        self.assertNotIn("处理人", alive)

    def test_rename_type_change_keeps_column(self):
        fields = [dict(FIELDS[0], type="text")] + [f for f in FIELDS[1:]]
        got = matters.set_fields(home=self.home, matter="告警", fields=fields)
        self.assertEqual(got["changed"], ["告警等级"])
        self.assertEqual(got["added"], [])


class AggregateTest(unittest.TestCase):
    """台账 → 指标序列：看清事实，别把「没数据」当成 0。"""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="matter-agg-"))
        matters.register(home=self.home, matter="告警", fields=[
            {"name": "告警等级", "type": "enum", "enum": ["1", "2"], "required": True},
            {"name": "内容", "type": "text", "required": True},
            {"name": "是否有效", "type": "enum", "enum": ["是", "否"]},
            {"name": "时间", "type": "datetime"},
        ])
        rows = [
            ("2026-10-03", "是"), ("2026-10-11", "否"), ("2026-10-20", "是"),
            ("2026-11-02", "是"), ("2026-11-09", "否"),
            ("2026-12-01", ""),
        ]
        for i, (day, ok) in enumerate(rows):
            matters.append(home=self.home, matter="告警",
                           values={"告警等级": "2", "内容": f"第{i}条",
                                   "是否有效": ok, "时间": day})

    def tearDown(self):
        import shutil
        shutil.rmtree(self.home, ignore_errors=True)

    def test_count_by_month(self):
        got = matters.aggregate(home=self.home, matter="告警", agg="count", period="month")
        self.assertEqual([(p["key"], p["value"]) for p in got["points"]],
                         [("2026-10", 3), ("2026-11", 2), ("2026-12", 1)])

    def test_ratio_skips_blank_rows_not_counts_as_fail(self):
        got = matters.aggregate(home=self.home, matter="告警", agg="ratio",
                                period="month", field="是否有效")
        by = {p["key"]: p for p in got["points"]}
        self.assertEqual(by["2026-10"]["value"], 66.7)      # 2/3
        self.assertEqual(by["2026-11"]["value"], 50.0)      # 1/2
        self.assertIsNone(by["2026-12"]["value"], "空值不能当 0 报，否则有效率凭空掉")
        self.assertEqual(by["2026-12"]["seen"], 0)

    def test_bad_date_rows_are_counted_not_silently_dropped(self):
        matters.append(home=self.home, matter="告警",
                       values={"告警等级": "1", "内容": "只有模糊日期的", "时间": "补记"})
        got = matters.aggregate(home=self.home, matter="告警", agg="count", period="month")
        self.assertEqual(got["skipped"], 1)
        self.assertIn("没有可用日期", got["note"])

    def test_week_period(self):
        got = matters.aggregate(home=self.home, matter="告警", agg="count", period="week")
        self.assertTrue(all("-W" in p["key"] for p in got["points"]))
        self.assertEqual(sum(p["value"] for p in got["points"]), 6)

    def test_group_by_returns_buckets_by_count_desc(self):
        """构成看的是「谁占大头」：按条数降序，不是按字典序。"""
        matters.append(home=self.home, matter="告警",
                       values={"告警等级": "1", "内容": "又一条一级的", "时间": "2026-12-02"})
        got = matters.aggregate(home=self.home, matter="告警", agg="count", group_by="告警等级")
        self.assertEqual([(p["key"], p["value"]) for p in got["points"]], [("2", 6), ("1", 1)])
        self.assertIn("按「告警等级」分组", got["note"])

    def test_group_by_unknown_column_is_refused(self):
        with self.assertRaises(matters.MatterError) as ctx:
            matters.aggregate(home=self.home, matter="告警", agg="count", group_by="级别")
        self.assertIn("级别", str(ctx.exception))

    def test_ratio_truthy_value_missing_gets_a_note(self):
        got = matters.aggregate(home=self.home, matter="告警", agg="ratio",
                                period="month", field="是否有效", truthy="有效")
        self.assertIn("一直是 0", got["note"])


class OkrLedgerMergeTest(unittest.TestCase):
    """KR 的数值可以从台账来，但不能把 run 的读数挤掉。"""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="matter-okr-"))
        self.root = self.home / "goal_v3" / "g1"
        self.root.mkdir(parents=True)
        matters.register(home=self.home, matter="告警", fields=[
            {"name": "告警等级", "type": "enum", "enum": ["1", "2"], "required": True},
            {"name": "内容", "type": "text", "required": True},
            {"name": "时间", "type": "datetime"},
        ])
        for i, day in enumerate(["2026-11-03", "2026-11-12", "2026-12-01", "2026-12-08"]):
            matters.append(home=self.home, matter="告警",
                           values={"告警等级": "2", "内容": f"第{i}条", "时间": day})

    def tearDown(self):
        import shutil
        shutil.rmtree(self.home, ignore_errors=True)

    def _build(self, checks):
        from autoloop.goal_v3 import okr
        from autoloop.goal_v3.store import GoalStore
        store = GoalStore(self.root)
        goal = {"id": "g1", "title": "提升告警有效性", "period": "2026Q4",
                "deadline": "2026-12-31", "checks": checks}
        return okr.build(store, goal, "2026-12-25T10:00:00+08:00", home=self.home)

    def test_ledger_points_feed_kr(self):
        model = self._build([{
            "id": "k1", "type": "metric", "description": "告警数每月不超过 50",
            "target": "<=50", "unit": "条",
            "source": {"kind": "matter", "matter": "告警", "agg": "count", "period": "month"},
        }])
        kr = model["krs"][0]
        self.assertEqual(kr["status"], "pass")
        self.assertEqual(kr["current"], 2.0)
        self.assertEqual(kr["source_text"], "事项「告警」 · 月度计数")
        self.assertEqual([p["value"] for p in kr["points"]], [2, 2])
        self.assertTrue(all(p["src"] == "matter" for p in kr["points"]))

    def test_run_points_survive_alongside_ledger(self):
        from autoloop.goal_v3.store import GoalStore
        store = GoalStore(self.root)
        store.save_run("g1", 1, {
            "id": 1, "started_at": "2026-10-15T09:00:00+08:00",
            "ended_at": "2026-10-15T09:05:00+08:00",
            "verify": {"checks": [{"id": "k1", "observed": "31", "status": "pass"}]},
        })
        model = self._build([{
            "id": "k1", "type": "metric", "description": "告警数每月不超过 50",
            "target": "<=50", "unit": "条",
            "source": {"kind": "matter", "matter": "告警", "agg": "count", "period": "month"},
        }])
        trace = model["krs"][0]["points"]
        self.assertEqual(sorted({p["src"] for p in trace}), ["matter", "run"])

    def test_ledger_error_does_not_break_page(self):
        model = self._build([{
            "id": "k1", "type": "metric", "description": "告警数",
            "target": "<=50", "unit": "条",
            "source": {"kind": "matter", "matter": "没这块表", "agg": "count"},
        }])
        kr = model["krs"][0]
        self.assertEqual(kr["status"], "nodata")
        self.assertIn("没登记过", kr["ledger_error"])

    def test_set_check_source_persists_and_unlinks(self):
        """目标侧只写引用：选好事项就落进 check.source，解除就是把这段删掉。"""
        import os
        from autoloop.goal_v3.service import GoalV3Service
        from autoloop.goal_v3.store import GoalStore
        old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)   # service 内部按数据目录找台账
        self.addCleanup(lambda: os.environ.pop("AGENT_AUTOLOOP_HOME", None) if old is None
                        else os.environ.__setitem__("AGENT_AUTOLOOP_HOME", old))
        svc = GoalV3Service(self.root)
        GoalStore(self.root).save_goal({
            "id": "g1", "title": "提升告警有效性", "cwd": str(self.root),
            "checks": [{"id": "k1", "type": "metric", "description": "告警数",
                        "target": "<=50", "unit": "条"}],
        })
        got = svc.set_check_source("g1", "k1", {
            "kind": "matter", "matter": "告警", "agg": "count", "period": "month"})
        saved = [c for c in got["goal"]["checks"] if c["id"] == "k1"][0]
        self.assertEqual(saved["source"]["matter"], "告警")
        # 没登记过的事项不许挂
        with self.assertRaises(ValueError) as ctx:
            svc.set_check_source("g1", "k1", {"kind": "matter", "matter": "不存在的事项"})
        self.assertIn("没登记过", str(ctx.exception))
        # 占比必须说清按哪一列
        with self.assertRaises(ValueError) as ctx:
            svc.set_check_source("g1", "k1", {"kind": "matter", "matter": "告警", "agg": "ratio"})
        self.assertIn("哪一列", str(ctx.exception))
        # 解除
        cleared = svc.set_check_source("g1", "k1", {"kind": ""})
        self.assertNotIn("source", [c for c in cleared["goal"]["checks"] if c["id"] == "k1"][0])


class EnumOptionTest(unittest.TestCase):
    """选项类字段只能从用户定的范围里选；范围本身可以在表单确认时当场改。"""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="matter-enum-"))
        matters.register(home=self.home, matter="提交", fields=[
            {"name": "内容", "type": "text", "required": True},
            {"name": "类型", "type": "enum", "enum": ["功能", "修复"], "derived": True},
        ])

    def tearDown(self):
        import shutil
        shutil.rmtree(self.home, ignore_errors=True)

    def _fields(self):
        return {f["name"]: f for f in matters.list_matters(home=self.home)[0]["fields"]}

    def test_value_outside_options_is_refused(self):
        with self.assertRaises(matters.MatterError) as ctx:
            matters.append(home=self.home, matter="提交", values={"内容": "x", "类型": "重构"})
        self.assertIn("只能从这几个里选", str(ctx.exception))

    def test_obvious_variant_lands_on_the_option(self):
        got = matters.append(home=self.home, matter="提交",
                             values={"内容": "x", "类型": " 修复类 "})
        self.assertEqual(got["values"]["类型"], "修复")

    def test_options_can_be_extended_at_confirm_time(self):
        """用户在表单里加了个新选项并直接选它：先写回表头，再按新范围校验这一条。"""
        got = matters.append(home=self.home, matter="提交",
                             values={"内容": "撤掉频道线", "类型": "下线"},
                             options={"类型": ["功能", "修复", "下线"]})
        self.assertEqual(got["values"]["类型"], "下线")
        self.assertEqual(self._fields()["类型"]["enum"], ["功能", "修复", "下线"])

    def test_narrowing_options_reports_stale_rows(self):
        matters.append(home=self.home, matter="提交", values={"内容": "a", "类型": "修复"})
        got = matters.set_fields(home=self.home, matter="提交",
                                 fields=[{"name": "内容", "type": "text", "required": True},
                                         {"name": "类型", "type": "enum", "enum": ["功能"],
                                          "derived": True}])
        self.assertEqual(got["stale_values"].get("类型"), {"修复": 1})
        self.assertIn("旧值不在新选项里", got["message"])

    def test_derived_column_can_be_rejudged_but_not_swapped_for_new_option(self):
        matters.append(home=self.home, matter="提交", values={"内容": "x", "类型": "功能"})
        ok = matters.update_row(home=self.home, matter="提交", row=2, values={"类型": "修 复"})
        self.assertEqual(ok["values"]["类型"], "修复")
        with self.assertRaises(matters.MatterError):
            matters.update_row(home=self.home, matter="提交", row=2, values={"类型": "重构"})

    def test_fact_column_edit_needs_explicit_flag(self):
        matters.append(home=self.home, matter="提交", values={"内容": "原文"})
        with self.assertRaises(matters.MatterError) as ctx:
            matters.update_row(home=self.home, matter="提交", row=2, values={"内容": "改过"})
        self.assertIn("事实列", str(ctx.exception))
        got = matters.update_row(home=self.home, matter="提交", row=2,
                                 values={"内容": "改过"}, allow_fact=True)
        self.assertEqual(got["values"]["内容"], "改过")


class ConcurrentWriteTest(unittest.TestCase):
    """两个进程同时往一张表里写：谁也不能把对方的数据覆盖掉。

    台账的真实现场就是这样——hub 进程和 agent 的 MCP 进程各开一个进程写同一本 xlsx。
    靠的是 `事项表格/.lock/<stem>.lock` 上的文件锁 + tmp 原子替换。
    """

    N = 20

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="matter-race-"))
        self.item = matters.register(home=self.home, matter="提交", fields=[
            {"name": "内容", "type": "text", "required": True},
        ])

    def tearDown(self):
        import shutil
        shutil.rmtree(self.home, ignore_errors=True)

    def test_two_processes_do_not_lose_rows(self):
        import subprocess
        child = (
            "import sys\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "from autoloop.factory import matters\n"
            f"home, tag, n = {str(self.home)!r}, sys.argv[1], {self.N}\n"
            "for i in range(n):\n"
            "    matters.append(home=home, matter='提交', values={'内容': f'{tag}{i:02d}'})\n"
        )
        procs = [subprocess.Popen([sys.executable, "-c", child, tag],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                 for tag in ("a", "b")]
        outs = [p.communicate(timeout=180)[0] for p in procs]
        self.assertEqual([p.returncode for p in procs], [0, 0], "\n".join(outs))

        rows = matters.rows(home=self.home, matter="提交", limit=999)["rows"]
        self.assertEqual(len(rows), self.N * 2, "并发写丢了行")
        seqs = [r["序号"] for r in rows]
        self.assertEqual(len(set(seqs)), self.N * 2, f"序号重复：{sorted(seqs)}")
        contents = {r["内容"] for r in rows}
        self.assertEqual(len(contents), self.N * 2)


if __name__ == "__main__":
    unittest.main()
