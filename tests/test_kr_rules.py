"""KR 定义与判定规则：from_raw 的拒收条件、批量装载、进度与重复判定。

这块是「目标定义」的地基：一条 KR 写错，后面所有轮的判定都跟着错。
用例只覆盖纯函数，不碰 kernel / 服务，跑起来是毫秒级。
"""

from __future__ import annotations

import unittest

from autoloop import kr as krlib
from autoloop.kr import KeyResult


def build(**kw) -> KeyResult:
    raw = {"title": "覆盖率", "script_check": True, "verify_command": "python v.py"}
    raw.update(kw)
    return KeyResult.from_raw(raw, 1)


class FromRawRejectsTest(unittest.TestCase):
    def test_not_a_dict(self):
        with self.assertRaises(ValueError):
            KeyResult.from_raw("不是对象", 1)

    def test_missing_title(self):
        with self.assertRaises(ValueError) as ctx:
            KeyResult.from_raw({"script_check": True, "verify_command": "x"}, 2)
        self.assertIn("第 2 个 KR 缺标题", str(ctx.exception))

    def test_script_check_without_command(self):
        with self.assertRaises(ValueError) as ctx:
            KeyResult.from_raw({"title": "覆盖率", "script_check": True}, 1)
        self.assertIn("没有填脚本命令", str(ctx.exception))

    def test_process_kr_cannot_cover_files(self):
        with self.assertRaises(ValueError) as ctx:
            KeyResult.from_raw({"title": "周会", "process": True,
                                "covers": ["reports/a.md"]}, 1)
        self.assertIn("过程指标", str(ctx.exception))

    def test_file_kr_cannot_have_guards(self):
        with self.assertRaises(ValueError) as ctx:
            KeyResult.from_raw({"title": "覆盖率", "guards": ["README.md"]}, 1)
        self.assertIn("不能配置约束文件", str(ctx.exception))


class FromRawDefaultsTest(unittest.TestCase):
    def test_defaults_to_agent_review(self):
        kr = KeyResult.from_raw({"title": "能被复核就行"}, 1)
        self.assertTrue(kr.agent_review)
        self.assertFalse(kr.script_check)
        self.assertEqual(kr.status, "pending")

    def test_two_checks_can_coexist(self):
        kr = build(agent_review=True)
        self.assertTrue(kr.script_check)
        self.assertTrue(kr.agent_review)
        self.assertEqual(kr.verify_command, "python v.py")

    def test_gate_only_counts_with_script_check(self):
        kr = KeyResult.from_raw({"title": "硬门禁", "gate": True}, 1)
        self.assertFalse(kr.gate)
        kr = build(gate=True)
        self.assertTrue(kr.gate)

    def test_unknown_status_falls_back(self):
        kr = build(status="糊了", script_status="乱写")
        self.assertEqual(kr.status, "pending")
        self.assertEqual(kr.script_status, "not_run")

    def test_covers_are_normalized(self):
        kr = build(covers=["./reports//a.md", "reports\\b.md"])
        self.assertEqual(kr.covers, ["reports/a.md", "reports/b.md"])

    def test_contract_declared_only_when_fields_present(self):
        self.assertFalse(build().contract_declared)
        self.assertTrue(build(covers=["reports/a.md"]).contract_declared)
        self.assertTrue(build(process=True).contract_declared)

    def test_text_fields_are_trimmed(self):
        kr = build(title="  覆盖率  ", target="  " + "9" * 400)
        self.assertEqual(kr.title, "覆盖率")
        self.assertEqual(len(kr.target), krlib.MAX_KR_TARGET)

    def test_round_trip_dict(self):
        kr = build(covers=["reports/a.md"], gate=True)
        again = KeyResult.from_raw(kr.to_dict(), 1)
        self.assertEqual(again.to_dict(), kr.to_dict())

    def test_view_hides_internals_when_public(self):
        kr = build(covers=["reports/a.md"])
        self.assertNotIn("verify_command", kr.view(public=True))
        self.assertIn("verify_command", kr.view())


class NormalizeKrsTest(unittest.TestCase):
    def test_rejects_non_list(self):
        with self.assertRaises(ValueError):
            krlib.normalize_krs({"a": 1})

    def test_rejects_empty(self):
        with self.assertRaises(ValueError):
            krlib.normalize_krs([])

    def test_rejects_too_many(self):
        items = [{"title": f"KR{i}"} for i in range(11)]
        with self.assertRaises(ValueError) as ctx:
            krlib.normalize_krs(items)
        self.assertIn("最多", str(ctx.exception))

    def test_duplicate_ids_get_new_ones(self):
        krs = krlib.normalize_krs([
            {"id": "dup", "title": "A"},
            {"id": "dup", "title": "B"},
        ])
        self.assertEqual(len({k.id for k in krs}), 2)

    def test_requires_at_least_one_required(self):
        with self.assertRaises(ValueError) as ctx:
            krlib.normalize_krs([{"title": "A", "required": False}])
        self.assertIn("必选", str(ctx.exception))


class LoadKrsTest(unittest.TestCase):
    def test_non_list_returns_empty(self):
        self.assertEqual(krlib.load_krs(None), [])
        self.assertEqual(krlib.load_krs("x"), [])

    def test_bad_entries_are_skipped(self):
        out = krlib.load_krs([{"title": "好"}, {"bad": 1}, "字符串"])
        self.assertEqual([k.title for k in out], ["好"])


class TextHelpersTest(unittest.TestCase):
    def test_definition_text_joins_filled_parts(self):
        text = krlib.definition_text(scope="发布", timeline="Q4", cost="",
                                    quality="无 P0", boundary="只改本仓库")
        self.assertIn("范围：发布", text)
        self.assertNotIn("成本", text)
        self.assertIn("执行边界：只改本仓库", text)

    def test_definition_text_is_capped(self):
        self.assertLessEqual(len(krlib.definition_text(scope="x" * 9000)), 6000)

    def test_acceptance_text_marks_required_and_optional(self):
        krs = [build(required=True), build(title="次要", required=False)]
        text = krlib.acceptance_text(krs)
        self.assertIn("KR1（必选）", text)
        self.assertIn("KR2（可选）", text)
        self.assertEqual(krlib.acceptance_text([]), "")


class ProgressTest(unittest.TestCase):
    def test_percent_only_counts_required(self):
        krs = [build(), build(title="次要", required=False)]
        krs[0].status = "passed"
        krs[1].status = "failed"
        data = krlib.progress(krs)
        self.assertEqual(data["percent"], 100)
        self.assertEqual(data["failed"], 1)
        self.assertEqual(data["required_total"], 1)

    def test_no_required_does_not_divide_by_zero(self):
        self.assertEqual(krlib.progress([])["percent"], 0)


class DuplicateTest(unittest.TestCase):
    def test_same_title_is_duplicate(self):
        cand = KeyResult.from_raw({"title": "单元测试覆盖率"}, 1)
        self.assertTrue(krlib.is_duplicate(
            cand, [KeyResult.from_raw({"title": "单元测试覆盖率"}, 1)]))

    def test_unrelated_title_is_not_duplicate(self):
        cand = KeyResult.from_raw({"title": "发布说明齐备"}, 1)
        self.assertFalse(krlib.is_duplicate(
            cand, [KeyResult.from_raw({"title": "单元测试覆盖率"}, 1)]))

    def test_empty_title_is_duplicate(self):
        self.assertTrue(krlib.is_duplicate({"title": ""},
                                           [KeyResult.from_raw({"title": "任意"}, 1)]))

    def test_dict_candidates_work(self):
        self.assertTrue(krlib.is_duplicate({"title": "单元测试覆盖率"},
                                           [{"title": "单元测试覆盖率"}]))

    def test_requirement_keys_hit_twice_is_duplicate(self):
        cand = {"title": "发布前检查 P0 缺陷", "keys": ["发布", "缺陷"]}
        self.assertTrue(krlib.is_duplicate(
            cand, [{"title": "发布前的缺陷清零"}]))


class EvidenceTest(unittest.TestCase):
    def test_string_evidence_becomes_text(self):
        kr = KeyResult.from_raw({"title": "x", "evidence": ["我检查过了"]}, 1)
        self.assertEqual(kr.evidence[0]["type"], "text")

    def test_empty_evidence_is_dropped(self):
        kr = KeyResult.from_raw({"title": "x",
                                 "evidence": [{"type": "file"}, "  "]}, 1)
        self.assertEqual(kr.evidence, [])

    def test_unknown_type_falls_back_to_text(self):
        kr = KeyResult.from_raw({"title": "x",
                                 "evidence": [{"type": "瞎写", "ref": "a"}][:1]}, 1)
        row = kr.evidence[0]
        self.assertEqual(row["type"], "text")
        self.assertEqual(row["ref"], "a")

    def test_evidence_capped(self):
        rows = [{"type": "file", "ref": f"f{i}"} for i in range(9)]
        kr = KeyResult.from_raw({"title": "x", "evidence": rows}, 1)
        self.assertEqual(len(kr.evidence), krlib.MAX_KR_EVIDENCE)


if __name__ == "__main__":
    unittest.main()
