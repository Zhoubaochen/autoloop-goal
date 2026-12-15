"""contract.py（交付物 / KR 契约）纯函数与校验规则测试。

这个模块不依赖 Kernel，全部是确定性输入输出，所以直接喂结构化对象，
按「错误码 + 字段」断言，避免只断言「有报错」这种糊过去的写法。
"""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from autoloop import contract as C


def kr(kid="kr1", title="交付文件", *, process=False, covers=None, guards=None,
       script_check=False, agent_review=True, verify_command="", target="t"):
    return SimpleNamespace(id=kid, title=title, target=target, process=process,
                           covers=list(covers or []), guards=list(guards or []),
                           script_check=script_check, agent_review=agent_review,
                           verify_command=verify_command)


def goal(*, deliverables=None, krs=None, verification_only=False):
    return SimpleNamespace(deliverable_requirements=list(deliverables or []),
                           krs=list(krs or []),
                           verification_only=verification_only)


def task(seq, *, outputs=None, final_outputs=None, deps=None, key=""):
    return SimpleNamespace(seq=seq, task_key=key, title=f"步骤{seq}",
                           instruction="做点事", acceptance="有产出",
                           outputs=list(outputs or []),
                           final_outputs=list(final_outputs or []),
                           deps=list(deps or []))


def cp(key="c1", **kw):
    base = dict(key=key, title="检查", instruction="看一遍", anchor_type="task",
                anchor_task_key="t1", after_sec=0, window_sec=60, kind="agent",
                required=True, artifact="")
    base.update(kw)
    return SimpleNamespace(**base)


def codes(issues):
    return [i["code"] for i in issues]


def fields(issues):
    return [i["field"] for i in issues]


class NormalizePathTest(unittest.TestCase):
    def test_cleans_separators_and_dots(self):
        self.assertEqual(C.normalize_path("a\\b\\c.md"), "a/b/c.md")
        self.assertEqual(C.normalize_path("./a//b.md"), "a/b.md")
        self.assertEqual(C.normalize_path("  report/week.md  "), "report/week.md")
        self.assertEqual(C.normalize_path(None), "")
        self.assertEqual(C.normalize_path(123), "123")


class PathErrorTest(unittest.TestCase):
    def test_layout_errors(self):
        self.assertEqual(C.path_error("")[0], "DELIV_EMPTY")
        self.assertEqual(C.path_error("https://x.com/a.md")[0], "DELIV_URL")
        self.assertEqual(C.path_error("/abs/a.md")[0], "DELIV_ABSOLUTE")
        self.assertEqual(C.path_error("C:/abs/a.md")[0], "DELIV_ABSOLUTE")
        self.assertEqual(C.path_error("reports/")[0], "DELIV_DIRECTORY")
        self.assertEqual(C.path_error("a/../b.md")[0], "DELIV_TRAVERSAL")
        self.assertEqual(C.path_error("reports/week.md"), ("", ""))

    def test_with_workspace(self):
        ws = tempfile.mkdtemp()
        base = Path(ws)
        (base / "reports").mkdir()
        (base / "reports" / "ok.md").write_text("x", encoding="utf-8")
        self.assertEqual(C.path_error("reports/ok.md", ws), ("", ""))
        (base / "reports" / "dir").mkdir()
        self.assertEqual(C.path_error("reports/dir", ws)[0], "DELIV_DIRECTORY")
        if os.name != "nt":                      # Windows 上建符号链接要特权
            link = base / "reports" / "link.md"
            try:
                link.symlink_to(base / "reports" / "ok.md")
                self.assertEqual(C.path_error("reports/link.md", ws)[0], "DELIV_SYMLINK")
            except OSError:
                pass
        self.assertEqual(C.path_error("reports/ok.md", str(base / "不存在"))[0], "")


class HashTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.file = self.tmp / "a.md"
        self.file.write_text("hello", encoding="utf-8")
        self.empty = self.tmp / "empty.md"
        self.empty.write_text("", encoding="utf-8")

    def test_file_and_read_hash(self):
        self.assertEqual(len(C.file_hash(self.file)), 64)
        self.assertEqual(C.read_hash(self.file), C.file_hash(self.file))
        self.assertEqual(C.read_hash(self.empty), "")
        self.assertEqual(C.read_hash(self.tmp / "missing.md"), "")

    def test_artifact_error(self):
        self.assertEqual(C.artifact_error(self.file), ("", ""))
        self.assertEqual(C.artifact_error(self.empty)[0], "ARTIFACT_EMPTY")
        self.assertEqual(C.artifact_error(self.tmp / "missing.md")[0], "ARTIFACT_MISSING")
        self.assertEqual(C.artifact_error(self.tmp)[0], "ARTIFACT_DIRECTORY")

    def test_snapshot_and_baseline(self):
        g = goal(deliverables=["a.md", "empty.md", "missing.md", ""])
        snap = C.snapshot(g, str(self.tmp))
        self.assertEqual(snap["a.md"], C.file_hash(self.file))
        self.assertEqual(snap["empty.md"], "")
        self.assertEqual(snap["missing.md"], "")
        self.assertNotIn("", snap)
        base = C.baseline(g, str(self.tmp))
        self.assertEqual(base["a.md"]["baseline_hash"], snap["a.md"])
        self.assertEqual(base["a.md"]["baseline_mode"], "initial")
        self.assertFalse(base["a.md"]["last_round_file_ok"])


class ConflictTest(unittest.TestCase):
    def test_guard_written_and_shared(self):
        g = goal(deliverables=["reports/week.md"],
                 krs=[kr("k1", process=True, guards=["reports/week.md"]),
                      kr("k2", covers=["reports/week.md"]),
                      kr("k3", covers=["reports/week.md"], title="另一条")])
        tasks = [task(1, outputs=["reports/week.md"]),
                 task(2, outputs=["reports/week.md"])]
        pairs = C.conflict_pairs(g, tasks)
        kinds = {p["kind"] for p in pairs}
        self.assertIn("guard_written", kinds)
        self.assertIn("shared_deliverable", kinds)
        self.assertIn("shared_writers", kinds)
        hard = C.effective_hard(pairs)
        self.assertTrue(all(p["severity"] == "hard" for p in hard))
        # 填了覆盖理由的 hard 不再算 hard
        hard[0]["override"] = {"note": "人工确认过"}
        self.assertEqual(len(C.effective_hard(pairs)), len(hard) - 1)

    def test_no_final_writer(self):
        g = goal(deliverables=["out.md"], krs=[kr("k", covers=["out.md"])])
        pairs = C.conflict_pairs(g, [task(1, outputs=["out.md"])])
        self.assertIn("no_final_writer", {p["kind"] for p in pairs})
        pairs2 = C.conflict_pairs(g, [task(1, outputs=["out.md"],
                                          final_outputs=["out.md"])])
        self.assertEqual(pairs2, [])

    def test_merge_conflicts_dedupe_and_defaults(self):
        base = [{"id": "a", "kind": "guard_written", "severity": "hard",
                 "path": "a\\b.md", "message": "x" * 600, "override": {"note": "n"}}]
        extra = [{"id": "a", "kind": "guard_written"},
                 {"kind": "agent_candidate", "path": "./c.md", "reason": "理由"},
                 "不是字典"]
        merged = C.merge_conflicts(base, extra)
        self.assertEqual(len(merged), 2)                       # 重复 id 只留一条，非字典被丢掉
        self.assertEqual(merged[0]["id"], "a")
        self.assertRegex(merged[1]["id"], r"^[0-9a-f]{12}$")
        self.assertEqual(merged[0]["path"], "a/b.md")
        self.assertEqual(len(merged[0]["message"]), 500)
        self.assertEqual(merged[1]["severity"], "warn")
        self.assertEqual(merged[1]["message"], "理由")
        self.assertEqual(C.merge_conflicts(None, None), [])


class HashPayloadTest(unittest.TestCase):
    def test_contract_payload_and_hash(self):
        g = goal(deliverables=["a.md"], krs=[kr("k1", covers=["a.md"])])
        payload = C.contract_payload(g)
        self.assertEqual(payload["deliverables"], ["a.md"])
        self.assertEqual(payload["krs"][0]["id"], "k1")
        self.assertEqual(C.contract_hash(g), C.contract_hash(g))
        self.assertNotEqual(C.contract_hash(g), C.contract_hash(g, plan="改了计划"))

    def test_plan_payload(self):
        tasks = [task(2, outputs=["b.md"], deps=[1], key="t2"), task(1)]
        self.assertEqual([i["seq"] for i in C.plan_payload(tasks)], [1, 2])
        self.assertEqual(C.plan_payload(tasks)[0]["task_key"], "t1")
        payload = C.plan_payload(tasks, [cp("c2"), cp("c1")])
        self.assertEqual([c["key"] for c in payload["checkpoints"]], ["c1", "c2"])
        self.assertEqual(C.plan_hash(tasks), C.plan_hash(tasks))

    def test_contracts_equal(self):
        self.assertTrue(C.contracts_equal("a", "a"))
        self.assertFalse(C.contracts_equal("a", "b"))
        self.assertFalse(C.contracts_equal("", ""))

    def test_action_and_format(self):
        self.assertIn("相对路径", C.action_for("DELIV_ABSOLUTE"))
        self.assertIn("按提示修正", C.action_for("没这个码"))
        issues = [{"code": "DELIV_EMPTY", "field": "deliverable:0:path", "message": "空"},
                  {"code": "没这个码"}]
        text = C.format_issues(issues)
        self.assertIn("改哪里：deliverable:0:path", text)
        self.assertIn("原因：空", text)
        many = C.format_issues([{"code": "X"} for _ in range(10)])
        self.assertIn("还有 2 项", many)


class ValidateTest(unittest.TestCase):
    def test_create_stage_only_checks_kr_fields(self):
        g = goal(krs=[kr("k", covers=[], agent_review=True)])
        self.assertEqual(C.validate(g, [], stage="create"), [])
        bad = goal(krs=[kr("k", script_check=False, agent_review=False)])
        self.assertEqual(codes(C.validate(bad, [], stage="create")), ["KR_CHECK_MISSING"])

    def test_kr_field_conflicts(self):
        g = goal(deliverables=["a.md"],
                 krs=[kr("k1", process=True, covers=["a.md"]),
                      kr("k2", guards=["a.md"]),
                      kr("k3", script_check=True, verify_command="")])
        got = codes(C.validate(g, [], stage="create"))
        self.assertEqual(got.count("KR_PROCESS_CONFLICT"), 2)
        self.assertEqual(got.count("KR_CHECK_MISSING"), 1)

    def test_deliverable_path_issues(self):
        g = goal(deliverables=["a.md", "./a.md", "https://x/a.md"],
                 krs=[kr("k", covers=["a.md"])])
        got = codes(C.validate(g, [], stage="create"))
        self.assertIn("DELIV_DUPLICATE", got)
        self.assertIn("DELIV_URL", got)

    def test_unbound_and_uncovered(self):
        g = goal(deliverables=["a.md"], krs=[kr("k", covers=[])])
        got = codes(C.validate(g, [], stage="confirm"))
        self.assertIn("KR_UNBOUND", got)
        self.assertIn("DELIV_UNCOVERED", got)
        g2 = goal(deliverables=["a.md"], krs=[kr("k", covers=["b.md"])])
        self.assertIn("DELIV_UNCOVERED", codes(C.validate(g2, [], stage="create")))

    def test_verification_only_conflicts(self):
        g = goal(deliverables=["a.md"], verification_only=True,
                 krs=[kr("k", covers=["a.md"])])
        got = codes(C.validate(g, [task(1, outputs=["a.md"])], stage="confirm"))
        self.assertGreaterEqual(got.count("VERIFICATION_ONLY_CONFLICT"), 3)
        ok = goal(verification_only=True, krs=[kr("k", process=True, guards=[])])
        self.assertEqual(C.validate(ok, [task(1)], stage="confirm"), [])

    def test_goal_without_file_kr(self):
        g = goal(krs=[kr("k", process=True, guards=["/abs/guard.txt"])])
        got = codes(C.validate(g, [], stage="create"))
        self.assertIn("GOAL_NO_FILE_KR", got)
        self.assertIn("KR_GUARD_UNKNOWN", got)

    def test_task_outputs_and_writers(self):
        g = goal(deliverables=["a.md"], krs=[kr("k", covers=["a.md"])])
        # 声明了未确认的交付文件
        self.assertIn("TASK_OUTPUT_UNKNOWN",
                      codes(C.validate(g, [task(1, outputs=["b.md"])])))
        # 没有任务产出
        self.assertIn("TASK_OUTPUT_MISSING", codes(C.validate(g, [task(1)])))
        # 有产出但没最终写入者
        self.assertIn("TASK_FINAL_WRITER_MISSING",
                      codes(C.validate(g, [task(1, outputs=["a.md"])])))
        # 最终写入文件不在 outputs 里
        self.assertIn("TASK_OUTPUT_UNKNOWN",
                      codes(C.validate(g, [task(1, outputs=["a.md"],
                                                final_outputs=["b.md"])])))
        # 两个最终写入者
        got = codes(C.validate(g, [task(1, outputs=["a.md"], final_outputs=["a.md"]),
                                   task(2, outputs=["a.md"], final_outputs=["a.md"],
                                        deps=[1])]))
        self.assertIn("TASK_FINAL_WRITER_MISSING", got)

    def test_writer_order_and_deps(self):
        g = goal(deliverables=["a.md"], krs=[kr("k", covers=["a.md"])])
        # 最终写入者排在写入者前面
        got = codes(C.validate(g, [
            task(1, outputs=["a.md"], final_outputs=["a.md"]),
            task(2, outputs=["a.md"])]))
        self.assertIn("TASK_FINAL_WRITER_ORDER", got)
        # 最终写入者排在后面但不依赖写入者
        got2 = codes(C.validate(g, [
            task(1, outputs=["a.md"]),
            task(2, outputs=["a.md"], final_outputs=["a.md"])]))
        self.assertIn("TASK_FINAL_WRITER_ORDER", got2)
        # 正确：后置且依赖
        self.assertEqual(C.validate(g, [
            task(1, outputs=["a.md"]),
            task(2, outputs=["a.md"], final_outputs=["a.md"], deps=[1])]), [])
        # 依赖不存在 / 依赖排在自己后面
        got3 = codes(C.validate(g, [task(1, outputs=["a.md"],
                                         final_outputs=["a.md"], deps=[9, 2]),
                                     task(2)]))
        self.assertEqual(got3.count("TASK_FINAL_WRITER_ORDER"), 2)

    def test_guards_must_exist_when_workspace_given(self):
        ws = Path(tempfile.mkdtemp())
        (ws / "guard.txt").write_text("g", encoding="utf-8")
        g = goal(verification_only=True,
                 krs=[kr("k", process=True, guards=["guard.txt"])])
        self.assertEqual(C.validate(g, [], stage="create", workspace=str(ws)), [])
        g2 = goal(verification_only=True,
                  krs=[kr("k", process=True, guards=["nope.txt"])])
        self.assertIn("KR_GUARD_UNKNOWN",
                      codes(C.validate(g2, [], stage="create", workspace=str(ws))))

    def test_reachable_cycle(self):
        tasks = [task(1, deps=[2]), task(2, deps=[1]), task(3)]
        self.assertTrue(C._reachable(tasks, 1, 2))
        self.assertFalse(C._reachable(tasks, 3, 1))


class ArtifactVerdictTest(unittest.TestCase):
    def test_first_round(self):
        self.assertEqual(C.artifact_verdict({}, "", False)[0], "ARTIFACT_MISSING")
        self.assertEqual(C.artifact_verdict({}, "h", True), ("", ""))
        self.assertEqual(C.artifact_verdict({"baseline_mode": "revision",
                                             "baseline_hash": "b"}, "h", False),
                         ("", ""))
        self.assertEqual(C.artifact_verdict({"baseline_hash": ""}, "h", False), ("", ""))
        self.assertEqual(C.artifact_verdict({"baseline_hash": "b"}, "b", False)[0],
                         "ARTIFACT_STALE")
        self.assertEqual(C.artifact_verdict({"baseline_hash": "b"}, "c", False), ("", ""))

    def test_after_stale_round(self):
        state = {"last_round_hash": "h", "last_round_error": "ARTIFACT_STALE"}
        self.assertEqual(C.artifact_verdict(state, "h", False)[0], "ARTIFACT_STALE")
        self.assertEqual(C.artifact_verdict(state, "h2", False), ("", ""))
        state2 = {"last_round_hash": "h", "last_round_error": "stale"}
        self.assertEqual(C.artifact_verdict(state2, "h", False)[0], "ARTIFACT_STALE")
        self.assertEqual(C.artifact_verdict({"last_round_hash": "h",
                                             "last_round_file_ok": True}, "h", False),
                         ("", ""))
        self.assertEqual(C.artifact_verdict({"last_round_hash": "h",
                                             "last_round_error": "别的"}, "h", False),
                         ("", ""))


class ConstantsTest(unittest.TestCase):
    def test_error_code_table(self):
        self.assertIn("ARTIFACT_EMPTY", C.ARTIFACT_ERRORS)
        self.assertEqual(C.MAX_CONTRACT_CHANGES, 3)
        self.assertGreater(C.MAX_REVIEW_ROUNDS, 0)


if __name__ == "__main__":
    unittest.main()
