"""执行记录导出 Markdown 的单测。

用户诉求：执行记录里能点「导出 MD」，把这一轮 Agent 的响应存成文件。
这里盯四件事：
  1. 元信息（规则/状态/时间）和完整响应都在文件里；
  2. 没有原始输出时退回结论，两者都没有时给出明确说明，不出现空文件；
  3. 表格里的竖线/换行、响应里的 ``` 不会把 Markdown 结构弄坏；
  4. 接口真能把文件下载下来（文件名合法、Content-Type 是 markdown）。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop import exportmd  # noqa: E402
from autoloop.config import Config  # noqa: E402
from autoloop.kernel import Job, Kernel  # noqa: E402
from autoloop.store import Store  # noqa: E402


def _job(**kw):
    base = dict(id="job_test01", rule="daily-log-check", agent="fake",
                cwd="/tmp", prompt="检查 /var/log 下的 ERROR",
                event_id="ev_1", etype="cron.daily", object="daily", hop=1,
                status="done",
                output="第一段\n```\n第二段里的围栏\n```\n结束",
                reply="这一轮检查完成，发现 3 条 ERROR。")
    base.update(kw)
    return Job(**base)


class JobMarkdownTest(unittest.TestCase):
    def test_metadata_and_full_output(self):
        md = exportmd.job_markdown(_job(), member="管理员")
        self.assertTrue(md.startswith("# 任务 job_test01"))
        self.assertIn("| 规则 | daily-log-check |", md)
        self.assertIn("| 状态 | 完成 |", md)
        self.assertIn("| 导出人 | 管理员 |", md)
        self.assertIn("## Agent 响应", md)
        self.assertIn("这一轮检查完成", md)
        self.assertIn("检查 /var/log 下的 ERROR", md)   # 提示词在折叠区里

    def test_questions_section(self):
        qs = [{"title": "要继续吗", "text": "已清点 12 个文件",
               "options": ["继续", "暂停"], "answer": "继续"}]
        md = exportmd.job_markdown(_job(), qs)
        self.assertIn("## 本轮提问与回答", md)
        self.assertIn("**要继续吗**", md)
        self.assertIn("选项：继续 / 暂停", md)
        self.assertIn("回答：继续", md)

    def test_fence_grows_when_output_has_fences(self):
        md = exportmd.job_markdown(_job())
        # 正文里出现三反引号，围栏用四个就够；关键是外层比内层长
        self.assertIn("````\n第一段", md)

    def test_reply_is_kept_even_with_output(self):
        md = exportmd.job_markdown(_job())
        self.assertIn("## 结论", md)
        self.assertIn("发现 3 条 ERROR", md)

    def test_only_reply(self):
        md = exportmd.job_markdown(_job(output=""))
        self.assertIn("## 结论", md)
        self.assertNotIn("## Agent 响应", md)

    def test_empty_job_is_explicit(self):
        md = exportmd.job_markdown(_job(output="", reply=""))
        self.assertIn("没有捕获到响应内容", md)
        self.assertGreater(len(md), 50, "空响应也不该导出一个空文件")

    def test_receipt_block_hidden(self):
        j = _job(output="正文一段。\n\n```agent-autoloop\n{\"ask\": []}\n```")
        md = exportmd.job_markdown(j)
        self.assertNotIn('"ask"', md, "回执 JSON 不该出现在导出文件里")
        self.assertIn("回执块已隐藏", md)
        self.assertIn("正文一段。", md)

    def test_http_data_section(self):
        md = exportmd.job_markdown(_job(origin="http", via_ip="10.0.0.5", via_by="ci",
                                       data={"url": "https://ci.example/1", "commit": ""}))
        self.assertIn("## 投递内容（data）", md)
        self.assertIn('"url": "https://ci.example/1"', md)

    def test_filewatch_provenance_rows(self):
        md = exportmd.job_markdown(_job(origin="filewatch", changed="modified",
                                       object="/inbox/a.log", watch="/inbox、/tmp/in"))
        self.assertIn("| 变更 | 修改 |", md)
        self.assertIn("| 监控目录 | /inbox、/tmp/in |", md)

    def test_table_cell_escaping(self):
        md = exportmd.job_markdown(_job(rule="a|b", status="done",
                                        error="第一行\n第二行"))
        self.assertIn("| 规则 | a\\|b |", md)
        self.assertIn("第一行<br>第二行", md)


class ChainMarkdownTest(unittest.TestCase):
    """多轮任务链：一次导出要把每一轮的结论/响应都带上，不能只导第一轮。"""

    def _rounds(self):
        return [
            {"round": 1, "id": "job_r1", "status": "done",
             "created": "2026-11-09 10:00", "updated": "2026-11-09 10:05",
             "reply": "第一轮：清点完成，12 个文件。",
             "output": "第一轮原始响应。",
             "prompt": "第一轮提示词",
             "questions": [{"title": "要删吗", "options": ["删", "不删"],
                            "answer": "不删"}]},
            {"round": 2, "id": "job_r2", "status": "failed",
             "created": "2026-11-09 10:06", "updated": "2026-11-09 10:09",
             "reply": "", "output": "第二轮原始响应。", "error": "命令超时",
             "prompt": "第二轮提示词", "questions": []},
        ]

    def test_all_rounds_exported(self):
        j = _job()
        md = exportmd.chain_markdown(j, self._rounds(), member="管理员")
        self.assertTrue(md.startswith("# 任务链 job_test01"))
        self.assertIn("| 轮数 | 2 |", md)
        self.assertIn("## 各轮概览", md)
        self.assertIn("## 第 1 轮 · job_r1 · 完成", md)
        self.assertIn("## 第 2 轮 · job_r2 · 失败", md)
        self.assertIn("第一轮：清点完成", md)
        self.assertIn("第二轮原始响应", md)
        self.assertIn("命令超时", md)
        # 提问只挂在提问的那一轮
        self.assertIn("要删吗", md)
        self.assertEqual(md.count("## 第 1 轮 ·"), 1)

    def test_single_round_keeps_simple_format(self):
        j = _job()
        md = exportmd.chain_markdown(j, [{"round": 1, "id": "job_test01", "status": "done",
                                          "reply": "只有一轮", "output": "只有一轮响应"}])
        self.assertTrue(md.startswith("# 任务 job_test01"), "单轮不要套任务链的壳")
        self.assertNotIn("各轮概览", md)

    def test_prompt_per_round(self):
        md = exportmd.chain_markdown(_job(), self._rounds())
        self.assertIn("第一轮提示词", md)
        self.assertIn("第二轮提示词", md)


class FileNameTest(unittest.TestCase):
    def test_bad_chars_replaced(self):
        self.assertEqual(exportmd.safe_filename('日 报/2026:11*?.md'), "日 报-2026-11-.md")

    def test_empty_falls_back(self):
        self.assertEqual(exportmd.safe_filename("  ", fallback="job"), "job")

    def test_long_name_trimmed(self):
        self.assertLessEqual(len(exportmd.safe_filename("规" * 200)), 80)


class ExportRouteTest(unittest.TestCase):
    def setUp(self):
        try:
            import flask  # noqa: F401
        except ImportError:
            self.skipTest("没装 flask")
        self.home = Path(tempfile.mkdtemp(prefix="almd-"))
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        self.store = Store(self.home / "autoloop.db")
        self.kernel = Kernel(Config(agents={"fake": {"use": "command",
                                                     "command": ["true"]}}),
                            self.store)

    def tearDown(self):
        self.store.close()
        os.environ.pop("AGENT_AUTOLOOP_HOME", None)

    def test_download_markdown(self):
        from autoloop.sources.http import HttpSource
        from autoloop.webapp import create_app

        job = _job()
        self.kernel.jobs[job.id] = job
        client = create_app(HttpSource(self.kernel, self.kernel.config, {})).test_client()
        r = self.client_get(client, job.id)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertIn("text/markdown", r.headers["Content-Type"])
        self.assertIn("attachment", r.headers["Content-Disposition"])
        self.assertIn("daily-log-check-job_test01.md",
                      r.headers["Content-Disposition"].replace("%2D", "-"))
        body = r.get_data(as_text=True)
        self.assertIn("# 任务 job_test01", body)
        self.assertIn("这一轮检查完成", body)

    def test_multi_round_export_contains_every_round(self):
        """链上第 2 轮点导出，文件里第 1 轮的结论也要在。"""
        from autoloop.sources.http import HttpSource
        from autoloop.webapp import create_app

        j1 = _job(id="job_r1", reply="第一轮：清点完成。", output="第一轮响应。",
                  created="2026-11-09 10:00:00")
        j2 = _job(id="job_r2", root_id="job_r1", status="failed",
                  reply="", output="第二轮响应。", error="命令超时",
                  created="2026-11-09 10:06:00")
        self.kernel.jobs[j1.id] = j1
        self.kernel.jobs[j2.id] = j2
        client = create_app(HttpSource(self.kernel, self.kernel.config, {})).test_client()
        body = self.client_get(client, "job_r2").get_data(as_text=True)
        self.assertIn("任务链 job_r1", body)
        self.assertIn("第一轮：清点完成。", body)
        self.assertIn("第二轮响应。", body)
        self.assertIn("| 轮数 | 2 |", body)

    def test_missing_job_404(self):
        from autoloop.sources.http import HttpSource
        from autoloop.webapp import create_app

        client = create_app(HttpSource(self.kernel, self.kernel.config, {})).test_client()
        r = self.client_get(client, "job_nope")
        self.assertEqual(r.status_code, 404)

    @staticmethod
    def client_get(client, job_id):
        return client.get(f"/api/jobs/{job_id}/export.md")


if __name__ == "__main__":
    unittest.main()
