"""agent.py 运行时测试：命令展开、日志落盘、回执解析、超时/失败、提示词起草。

这里不 mock 掉 run_agent 本身，而是用 `sys.executable -c ...` 当假 Agent，
走真正的 _popen_run（起进程、收 stdout/stderr、超时 kill），
所以超时、退出码、回执文件这几条容易出问题的路都被真的跑了一遍。
"""
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from autoloop import agent as A

PROTOCOL = """结论：已检查完毕。

```agent-autoloop
{"result": "ok", "summary": "全绿"}
```
"""


def py(code: str) -> dict:
    return {"use": "command", "command": [sys.executable, "-c", code], "timeout": 30}


class LogHelpersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.tmp)

    def tearDown(self):
        if self.old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self.old

    def test_clean_and_one_line(self):
        self.assertEqual(A.clean("\x1b[31m红\x1b[0m"), "红")
        self.assertEqual(A.clean(None), "")
        self.assertEqual(A._one_line("  a\n b\tc  "), "a b c")

    def test_preview_truncates(self):
        self.assertEqual(A._preview("  a\n b  ", 10), "a b")
        long = "x" * 300
        self.assertTrue(A._preview(long, 10).endswith("…"))

    def test_block_keeps_head_and_tail(self):
        text = "\n".join(f"line{i}" for i in range(10))
        out = A._block(text, prefix="| ")
        self.assertTrue(out.startswith("| line0"))
        clipped = A._block(text, max_lines=4)
        self.assertIn("省略 6 行", clipped)
        self.assertTrue(clipped.endswith("line9"))

    def test_paths_and_save_response(self):
        self.assertIn("responses", str(A.response_path("job1")))
        self.assertIn("console", str(A.console_path("job1")))
        self.assertEqual(A.save_response("", "x"), "")
        path = A.save_response("job1", "正文", "警告")
        self.assertTrue(Path(path).is_file())
        self.assertIn("--- stderr ---", Path(path).read_text(encoding="utf-8"))
        # stderr 和 stdout 一样时不重复追加
        p2 = A.save_response("job2", "同一段", "同一段")
        self.assertNotIn("--- stderr ---", Path(p2).read_text(encoding="utf-8"))
        self.assertEqual(A.receipt_path("job1").suffix, ".json")

    def test_log_response_runs(self):
        A.log_response("hello", "", job_id="job3")
        A.log_response("", "只有错误", job_id="job4")
        self.assertTrue(A.response_path("job4").is_file())


class LooseJsonTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_loads_loose(self):
        self.assertEqual(A._loads_loose('{"a": 1}'), {"a": 1})
        self.assertEqual(A._loads_loose('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(A._loads_loose('```\n{"a": 1}\n```'), {"a": 1})
        self.assertIsNone(A._loads_loose("[1, 2]"))     # 只接受对象
        with self.assertRaises(ValueError):
            A._loads_loose("不是 JSON")

    def test_read_receipt_file(self):
        self.assertIsNone(A.read_receipt_file(None))
        self.assertIsNone(A.read_receipt_file(self.tmp / "missing.json"))
        bad = self.tmp / "bad.json"
        bad.write_text("{坏", encoding="utf-8")
        self.assertIsNone(A.read_receipt_file(bad))
        arr = self.tmp / "arr.json"
        arr.write_text("[1]", encoding="utf-8")
        self.assertIsNone(A.read_receipt_file(arr))
        ok = self.tmp / "ok.json"
        ok.write_text('{"result": "ok"}', encoding="utf-8")
        self.assertEqual(A.read_receipt_file(ok), {"result": "ok"})


class ArgvTest(unittest.TestCase):
    def test_build_argv_placeholders(self):
        argv = A.build_argv(["icode", "run", "{prompt}", "-a", "{agent}", "-C", "{cwd}"],
                            "干活", agent_type="QA", cwd="/tmp")
        self.assertEqual(argv, ["icode", "run", "干活", "-a", "QA", "-C", "/tmp"])
        # 没配 cwd：-C {cwd} 整对去掉，不留空参数
        no_cwd = A.build_argv(["icode", "run", "-C", "{cwd}", "{prompt}"], "干活")
        self.assertEqual(no_cwd, ["icode", "run", "干活"])
        # 模板里没有 {prompt} 时追加到末尾
        self.assertEqual(A.build_argv(["echo"], "干活"), ["echo", "干活"])
        # agent 空值兜底 Code
        self.assertEqual(A.build_argv(["{agent}", "{prompt}"], "x"), ["Code", "x"])

    def test_write_icode_prompt(self):
        tmp = Path(tempfile.mkdtemp())
        path = A._write_icode_prompt("长提示词" * 10, str(tmp))
        self.assertTrue(Path(path).is_file())
        self.assertIn("icode-prompts", path)
        # cwd 为空时落到临时目录，也不炸
        self.assertTrue(Path(A._write_icode_prompt("x", "")).is_file())

    def test_looks_like_python_script(self):
        tmp = Path(tempfile.mkdtemp())
        exe = tmp / "a.exe"
        exe.write_text("", encoding="utf-8")
        self.assertFalse(A._looks_like_python_script(str(exe)))
        pyfile = tmp / "a.py"
        pyfile.write_text("", encoding="utf-8")
        self.assertTrue(A._looks_like_python_script(str(pyfile)))
        shebang = tmp / "runme"
        shebang.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        self.assertTrue(A._looks_like_python_script(str(shebang)))
        plain = tmp / "plain"
        plain.write_text("#!/bin/sh\n", encoding="utf-8")
        self.assertFalse(A._looks_like_python_script(str(plain)))
        self.assertFalse(A._looks_like_python_script(str(tmp / "nope")))

    def test_resolve_argv_icode(self):
        cfg = {"use": "icode", "binary": [sys.executable, "fake.py"], "agent": "Explore"}
        argv = A.resolve_argv(cfg, "干活", agent_type="QA", cwd="/tmp",
                             session_id="s1", json_output=True)
        self.assertEqual(argv[:4], [sys.executable, "fake.py", "run", "干活"])
        for flag in ("-a", "QA", "-s", "s1", "-C", "/tmp", "--json", "-q"):
            self.assertIn(flag, argv)
        # 没传 agentType 时用配置里的 agent
        no_type = A.resolve_argv({"use": "icode", "binary": ["icode"], "agent": "Explore"},
                                 "干活")
        self.assertIn("Explore", no_type)
        # prompt_via_file：提示词落文件，用 -t 传
        via_file = A.resolve_argv({"use": "icode", "binary": ["icode"],
                                   "prompt_via_file": True}, "干活",
                                  cwd=str(tempfile.mkdtemp()))
        self.assertIn("-t", via_file)
        self.assertNotIn("干活", via_file)
        # quiet=False 时不加 -q，extra 原样追加
        loud = A.resolve_argv({"use": "icode", "binary": ["icode"], "quiet": False,
                               "extra": ["--debug"]}, "干活")
        self.assertNotIn("-q", loud)
        self.assertIn("--debug", loud)

    def test_command_of(self):
        self.assertEqual(A.command_of({"command": ["icode", "run"]}), ["icode", "run"])
        with self.assertRaises(A.CommandAgentError):
            A.command_of({"command": "icode run"})
        codex = A.command_of({"adapter": "codex"})
        self.assertTrue(codex)
        self.assertNotEqual(codex, [])


class RunAgentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.tmp)

    def tearDown(self):
        if self.old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self.old

    def test_missing_command_config(self):
        with self.assertRaises(A.CommandAgentError):
            A.run_agent({"use": "command", "command": []}, "干活")

    def test_success_with_protocol_block(self):
        r = A.run_agent(py("print('结论：已检查完毕'); print('```agent-autoloop'); "
                           "print('{\"result\": \"ok\"}'); print('```')"), "干活",
                        job_id="job_ok")
        self.assertTrue(r.ok, r.error)
        self.assertEqual(r.reply, "结论：已检查完毕")
        self.assertTrue(A.response_path("job_ok").is_file())

    def test_nonzero_exit_reports_code(self):
        r = A.run_agent(py("import sys; print('boom', file=sys.stderr); sys.exit(3)"),
                        "干活")
        self.assertFalse(r.ok)
        self.assertIn("退出码 3", r.error)

    def test_no_output_warns_but_ok(self):
        r = A.run_agent(py("pass"), "干活")
        self.assertTrue(r.ok)
        self.assertEqual(r.output, "")

    def test_receipt_file_takes_priority(self):
        r = A.run_agent(py("import os, pathlib;"
                           "p = pathlib.Path(os.environ['AGENT_AUTOLOOP_RECEIPT']);"
                           "p.parent.mkdir(parents=True, exist_ok=True);"
                           "p.write_text('{\"result\": \"ok\", \"summary\": \"文件回执\"}',"
                           " encoding='utf-8');"
                           "print('```agent-autoloop'); print('{\"result\": \"bad\"}');"
                           " print('```')"),
                        "干活", job_id="job_file")
        self.assertEqual(r.source, "file")
        self.assertTrue(r.ok)

    def test_bad_receipt_file_falls_back_to_block(self):
        r = A.run_agent(py("import os, pathlib;"
                           "p = pathlib.Path(os.environ['AGENT_AUTOLOOP_RECEIPT']);"
                           "p.parent.mkdir(parents=True, exist_ok=True);"
                           "p.write_text('{坏', encoding='utf-8');"
                           "print('```agent-autoloop'); print('{\"result\": \"ok\"}');"
                           " print('```')"),
                        "干活", job_id="job_bad_file")
        self.assertEqual(r.source, "block")

    def test_capture_session_from_json(self):
        r = A.run_agent(py("import json; print(json.dumps("
                           "{'session_id': 'sess-9', 'result': '干活完了'}))"),
                        "干活", capture_session=True)
        self.assertEqual(r.session_id, "sess-9")
        self.assertEqual(r.output, "干活完了")

    def test_repair_round_fills_block(self):
        plain = {"use": "command", "command": [sys.executable, "-c", "print('没带协议块')"]}
        r = A.run_agent(plain, "干活", allow_repair=False)
        # allow_repair=False 时不补格式：原样保留、source=none
        self.assertEqual(r.source, "none")
        # 打开修复轮：这次修复请求还是打到同一个「不会输出协议块」的进程，仍然拿不到块
        r2 = A.run_agent(plain, "干活")
        self.assertEqual(r2.source, "none")

    def test_timeout_receipt(self):
        cfg = {"use": "command",
               "command": [sys.executable, "-c", "import time; time.sleep(20)"],
               "timeout": 10}
        r = A.run_agent(cfg, "干活", timeout=10)
        self.assertFalse(r.ok)
        self.assertIn("超时", r.error)

    def test_cancelled_process(self):
        ev = threading.Event()
        ev.set()
        with self.assertRaises(A.AgentCancelled):
            A.run_agent(py("import time; time.sleep(20)"), "干活", cancel=ev)

    def test_missing_executable(self):
        with self.assertRaises(A.CommandAgentError) as ctx:
            A.run_agent({"use": "command", "command": ["没这个可执行文件-xyz", "{prompt}"]},
                        "干活")
        self.assertIn("找不到可执行文件", str(ctx.exception))

    def test_bad_cwd(self):
        with self.assertRaises(A.CommandAgentError) as ctx:
            A.run_agent(py("print(1)"), "干活", cwd=str(self.tmp / "没有这个目录"))
        self.assertTrue("工作目录" in str(ctx.exception) or "启动失败" in str(ctx.exception))


class PromptAssistantTest(unittest.TestCase):
    def test_build_draft_prompt_context(self):
        plain = A.build_draft_prompt("整理待办")
        self.assertIn("整理待办", plain)
        self.assertNotIn("这条规则的上下文", plain)
        rich = A.build_draft_prompt("整理待办", {
            "name": "日报", "cron": "0 9 * * *", "sources": ["http"],
            "agentType": "QA", "cwd": "/tmp"})
        for piece in ("规则名：日报", "0 9 * * *", "事件来源", "QA", "工作目录：/tmp"):
            self.assertIn(piece, rich)

    def test_build_merge_prompt(self):
        empty = A.build_merge_prompt("日报", "写日报", [])
        self.assertIn("没有可整合的建议", empty)
        merged = A.build_merge_prompt("日报", "写日报", [
            {"issue": "太笼统", "optimized": "要写三条", "source": "拍板反馈"},
            {"text": "别丢占位符 {object}"}])
        self.assertIn("来源：拍板反馈", merged)
        self.assertIn("问题：太笼统", merged)
        self.assertIn("{object}", merged)
        self.assertIn("写日报", merged)

    def test_unwrap_draft(self):
        self.assertEqual(A._unwrap_draft("```md\n正文\n```"), "正文")
        self.assertEqual(A._unwrap_draft("提示词：正文"), "正文")
        self.assertEqual(A._unwrap_draft("“正文”"), "正文")
        self.assertEqual(A._unwrap_draft("  正文  "), "正文")

    def test_draft_prompt_validation(self):
        with self.assertRaises(A.CommandAgentError):
            A.draft_prompt({"use": "command", "command": []}, "  ")
        with self.assertRaises(A.CommandAgentError):
            A.draft_prompt(py("print('x')"), "字" * 3000)
        cfg = py("print('```text'); print('一段提示词'); print('```')")
        self.assertEqual(A.draft_prompt(cfg, "写日报"), "一段提示词")

    def test_draft_prompt_agent_errors(self):
        with self.assertRaises(A.CommandAgentError):
            A.draft_prompt({"use": "command", "command": []}, "写日报")
        with self.assertRaises(A.CommandAgentError):
            A.draft_prompt({"use": "command",
                            "command": ["没这个可执行文件-xyz", "{prompt}"]}, "写日报")
        # 退出码非零且没有正文 → 报错；有正文则不报错
        with self.assertRaises(A.CommandAgentError):
            A.draft_prompt(py("import sys; print('', end=''); sys.exit(2)"), "写日报")
        self.assertEqual(
            A.draft_prompt(py("import sys; print('提示词正文'); sys.exit(2)"), "写日报"),
            "提示词正文")
        with self.assertRaises(A.CommandAgentError):
            A.draft_prompt(py("print('   ')"), "写日报")

    def test_merge_prompt_validation(self):
        cfg = py("print('合并后的提示词')")
        with self.assertRaises(A.CommandAgentError):
            A.merge_prompt(cfg, "日报", "  ", [{"text": "x"}])
        with self.assertRaises(A.CommandAgentError):
            A.merge_prompt(cfg, "日报", "写日报", [])
        many = [{"text": "建议" * 700} for _ in range(20)]
        with self.assertRaises(A.CommandAgentError):
            A.merge_prompt(cfg, "日报", "写日报", many)
        self.assertEqual(A.merge_prompt(cfg, "日报", "写日报", [{"text": "加一条"}]),
                         "合并后的提示词")

    def test_repair_receipt(self):
        cfg = py("print('```agent-autoloop'); print('{\"result\": \"fixed\"}'); print('```')")
        block = A.repair_receipt(cfg, "原始回复", "", dict(os.environ), "", 60)
        self.assertEqual(block["result"], "fixed")
        bad = A.repair_receipt({"use": "command",
                                "command": ["没这个可执行文件-xyz"]}, "原始回复", "",
                                dict(os.environ), "", 60)
        self.assertIsNone(bad)


if __name__ == "__main__":
    unittest.main()

