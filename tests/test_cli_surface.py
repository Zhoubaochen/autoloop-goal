"""CLI 全命令面：不启动服务、不跑 Agent，只把 `main(argv)` 的每条分支走一遍。

`autoloop/cli.py` 之前是 0% 覆盖：所有命令都只在真人手动敲的时候才会执行。
这里用临时 home（AGENT_AUTOLOOP_HOME）在进程内直接调 `cli.main()`，
把每个子命令的正常路径和一条错误路径都跑一遍，断言返回码与落盘结果。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from autoloop import cli


def run(argv, home) -> tuple[int, str]:
    """在临时 home 里跑一次 CLI，返回 (返回码, stdout+stderr)。"""
    old = os.environ.get("AGENT_AUTOLOOP_HOME")
    os.environ["AGENT_AUTOLOOP_HOME"] = str(home)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = cli.main(argv)
    finally:
        if old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = old
    return code, buf.getvalue()


class CliSurfaceTest(unittest.TestCase):
    def setUp(self):
        # Windows 上 SQLite 文件句柄可能还没释放，清理失败不应让用例变红
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp._ignore_cleanup_errors = True
        self.tmp.cleanup()

    # ---------- 帮助与只读命令 ----------
    def test_no_command_prints_help(self):
        code, out = run([], self.home)
        self.assertEqual(code, 0)
        self.assertIn("agent-autoloop", out)

    def test_templates_lists_goal_templates(self):
        code, out = run(["templates"], self.home)
        self.assertEqual(code, 0)
        self.assertIn("条检查", out)

    def test_agent_list_and_doctor(self):
        code, out = run(["agent", "list"], self.home)
        self.assertEqual(code, 0)
        # 没有任何 agents 配置时 doctor 必须报「没有匹配」而不是崩
        code, out = run(["agent", "doctor"], self.home)
        self.assertEqual(code, 1)
        self.assertIn("没有匹配", out)

    def test_agent_doctor_with_config(self):
        (self.home / "config.json").write_text(json.dumps({
            "agents": {"echo": {"use": "command", "command": ["definitely-not-here-xyz"]}},
        }), encoding="utf-8")
        code, out = run(["agent", "doctor", "echo"], self.home)
        self.assertEqual(code, 1)
        self.assertIn("echo:", out)
        # 指定不存在的名字
        code, out = run(["agent", "doctor", "nope"], self.home)
        self.assertEqual(code, 1)

    def test_prompt_audit_json(self):
        code, out = run(["prompt-audit", "--json"], self.home)
        self.assertIn(code, (0, 1))
        json.loads(out)

    def test_prompt_audit_text(self):
        code, out = run(["prompt-audit"], self.home)
        self.assertIn(code, (0, 1))
        self.assertTrue(out.strip())

    # ---------- 状态 / 校验 ----------
    def test_status_and_check(self):
        code, out = run(["status"], self.home)
        self.assertIsNone(code)  # status 只打印，返回码交给进程
        self.assertIn("待拍板", out)
        code, out = run(["check"], self.home)
        self.assertEqual(code, 0)
        self.assertIn("OK", out)

    def test_check_with_corrupt_rules_raises(self):
        (self.home / "rules.json").write_text("{not json", encoding="utf-8")
        # 现状：坏 rules.json 在 App() 构造阶段就抛 ValueError，还没进 main 的兜底分支。
        # 这里锁住现状，注释说明这是待收口的体验问题（错误信息不该是 traceback）。
        with self.assertRaises(ValueError) as ctx:
            run(["check"], self.home)
        self.assertIn("rules.json", str(ctx.exception))

    def test_check_warns_without_agents(self):
        (self.home / "config.json").write_text("{}", encoding="utf-8")
        code, out = run(["check"], self.home)
        self.assertEqual(code, 0)
        self.assertIn("未配置 agents", out)

    # ---------- 规则增删 ----------
    def test_add_replace_and_rm(self):
        argv = ["add", "daily", "--cron", "0 9 * * 1-5", "--prompt", "整理周报",
                "--agent-type", "code", "--cwd", str(self.home), "--to", "我"]
        code, out = run(argv, self.home)
        self.assertEqual(code, 0, out)
        rules = json.loads((self.home / "rules.json").read_text(encoding="utf-8"))["rules"]
        self.assertEqual(rules[0]["name"], "daily")
        self.assertEqual(rules[0]["agentType"], "Code")
        # 同名再建：没有 --replace 要拒
        code, out = run(argv, self.home)
        self.assertEqual(code, 1)
        self.assertIn("已存在", out)
        # 带 --replace 覆盖
        code, out = run(argv + ["--replace"], self.home)
        self.assertEqual(code, 0)
        rules = json.loads((self.home / "rules.json").read_text(encoding="utf-8"))["rules"]
        self.assertEqual(len([r for r in rules if r["name"] == "daily"]), 1)
        code, out = run(["rm", "daily"], self.home)
        self.assertEqual(code, 0)
        self.assertIn("已删除", out)
        code, out = run(["rm", "daily"], self.home)
        self.assertEqual(code, 1)
        self.assertIn("不存在", out)

    def test_add_rejects_bad_agent_type(self):
        code, out = run(["add", "x", "--cron", "0 9 * * *", "--prompt", "p",
                         "--agent-type", "Rocket"], self.home)
        self.assertEqual(code, 1)
        self.assertIn("只能是", out)

    def test_add_rejects_bad_cron(self):
        code, out = run(["add", "x", "--cron", "不是 cron", "--prompt", "p"], self.home)
        self.assertEqual(code, 2)
        self.assertIn("错误", out)

    # ---------- 卡片 ----------
    def test_answer_and_resolve_missing_card(self):
        code, out = run(["answer", "card_404", "0"], self.home)
        self.assertEqual(code, 1)
        self.assertIn("不存在", out)
        code, out = run(["resolve", "card_404"], self.home)
        self.assertEqual(code, 1)
        self.assertIn("不存在", out)

    def test_why_unknown_job(self):
        code, out = run(["why", "job_404"], self.home)
        self.assertEqual(code, 1)
        self.assertIn("未找到", out)

    def test_try_without_manual_rules(self):
        code, out = run(["try"], self.home)
        self.assertEqual(code, 1)
        self.assertIn("没有可手动触发", out)

    # ---------- 密钥 ----------
    def test_key_new_and_token(self):
        code, out = run(["key", "new"], self.home)
        self.assertEqual(code, 0, out)
        self.assertIn("accessToken:", out)
        cfg = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertIn("accessTokenHash", cfg["hub"])
        self.assertNotIn("accessToken", cfg["hub"])
        # 重设口令只换哈希，不动 sourceKey
        first_source = cfg["hub"].get("sourceKey")
        code, out = run(["key", "token"], self.home)
        self.assertEqual(code, 0)
        cfg = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["hub"].get("sourceKey"), first_source)

    # ---------- 备份 ----------
    def test_backup_create_list_logs_and_restore(self):
        (self.home / "rules.json").write_text('{"rules": []}', encoding="utf-8")
        code, out = run(["backup", "create"], self.home)
        self.assertEqual(code, 0, out)
        self.assertIn("已生成备份", out)
        code, out = run(["backup", "list"], self.home)
        self.assertEqual(code, 0)
        self.assertIn(".zip", out)
        code, out = run(["backup", "logs"], self.home)
        self.assertEqual(code, 0)
        self.assertIn("已导出日志", out)
        # 缺参数
        code, out = run(["backup", "restore"], self.home)
        self.assertEqual(code, 1)
        self.assertIn("用法", out)

    def test_backup_restore_round_trip(self):
        (self.home / "rules.json").write_text('{"rules": []}', encoding="utf-8")
        code, out = run(["backup", "create"], self.home)
        self.assertEqual(code, 0, out)
        zips = sorted((self.home / "backups").glob("*.zip"))
        self.assertTrue(zips, "备份文件没落到 backups/")
        (self.home / "rules.json").write_text('{"rules": [{"name": "dirty"}]}',
                                             encoding="utf-8")
        code, out = run(["backup", "restore", str(zips[-1]), "--force"], self.home)
        self.assertEqual(code, 0, out)
        self.assertIn("已恢复", out)
        rules = json.loads((self.home / "rules.json").read_text(encoding="utf-8"))["rules"]
        self.assertEqual(rules, [])

    # ---------- 停止 / 卸载 ----------
    def test_stop_without_service(self):
        code, out = run(["stop"], self.home)
        self.assertEqual(code, 1)
        self.assertIn("没有运行中的服务", out)

    def test_uninstall_requires_force(self):
        code, out = run(["uninstall"], self.home)
        self.assertEqual(code, 1)
        self.assertIn("--force", out)
        (self.home / "rules.json").write_text('{"rules": []}', encoding="utf-8")
        code, out = run(["uninstall", "--force"], self.home)
        self.assertEqual(code, 0)
        # Windows 上 SQLite 句柄可能还开着，只断言配置与规则被删掉
        self.assertFalse((self.home / "rules.json").exists())


if __name__ == "__main__":
    unittest.main()
