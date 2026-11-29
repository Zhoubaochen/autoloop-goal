"""核心机制测试：用假 Agent（python -c 脚本）验证完整流程。

运行：  python -m unittest discover -s tests -v
不依赖任何第三方库，也不需要 iCode / opencode。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autoloop.config import Config, cron_matches, load_rules  # noqa: E402
from autoloop.kernel import Kernel  # noqa: E402
from autoloop.protocol import Event, MAX_HOPS  # noqa: E402
from autoloop.store import Store  # noqa: E402
from autoloop.worker import Worker  # noqa: E402


def make_home(tmp: str) -> Path:
    home = Path(tmp) / "autoloop-home"
    home.mkdir(parents=True, exist_ok=True)
    (home / "rules.json").write_text(json.dumps({
        "rules": [{
            "name": "demo",
            "when": {"sources": ["test", "later"], "types": ["demo.run"]},
            "to": "tester",
            "agent": "fake",
            "prompt": "跑一下 {object}",
            "parallel": 1,
        }]
    }), encoding="utf-8")
    (home / "config.json").write_text(json.dumps({
        "agents": {"fake": {"use": "command",
                            "command": [sys.executable, "-c", "print('done: ' + __import__('sys').argv[1][:30])"]}},
        "channels": {"desktop": {"use": "desktop"}},
        "notify": [],
    }), encoding="utf-8")
    return home


def make_env(tmp: str) -> tuple[Config, Store, Kernel]:
    home = make_home(tmp)
    os.environ["AGENT_AUTOLOOP_HOME"] = str(home)
    config = Config.load(home / "config.json")
    store = Store(home / "autoloop.db")
    kernel = Kernel(config, store)
    kernel.reload_rules()
    return config, store, kernel


class FakeAgentWorker(Worker):
    """第一轮输出 ask 协议块（要拍板），之后正常完成。回执写进文件便于断言。"""

    def __init__(self, kernel, config, output_marker: Path):
        super().__init__(kernel, config)
        self.marker = output_marker
        self.runs = 0

    def run_once(self):
        job = self.kernel.claim_job()
        if job is None:
            return False
        self.runs += 1
        if self.runs == 1:
            script = (
                "print('先把活干了'); "
                "print('```agent-autoloop'); "
                "print('{\"ask\":[{\"title\":\"继续吗\",\"text\":\"下一步动作\","
                "\"options\":[\"继续\",\"停止\"]}]}'); "
                "print('```')"
            )
        else:
            script = "print('活全干完了，收工')"
        from autoloop.agent import run_agent
        r = run_agent({"use": "command", "command": [sys.executable, "-c", script]},
                      job.prompt, cwd=job.cwd)
        r.job_id = job.id
        summary = self.kernel.submit_receipt(r)
        self.marker.write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
        return True


class TestProtocol(unittest.TestCase):
    def test_protocol_block_parse(self):
        from autoloop.protocol import parse_protocol_block, split_protocol_block
        out = ("干活了\n```agent-autoloop\n"
               '{"ask":[{"title":"t","options":["a","b"]}]}\n```')
        self.assertEqual(parse_protocol_block(out)["ask"][0]["title"], "t")
        cleaned, data = split_protocol_block(out)
        self.assertIn("干活了", cleaned)
        self.assertNotIn("agent-autoloop", cleaned)

    def test_build_receipt(self):
        from autoloop.protocol import build_receipt
        out = "正文\n```agent-autoloop\n{\"notice\":[\"hi\"],\"later\":[60]}\n```"
        r = build_receipt("j1", out)
        self.assertTrue(r.ok)
        self.assertEqual(r.notice, ["hi"])
        self.assertEqual(r.later, [60])
        self.assertEqual(r.reply, "正文")


class TestClock(unittest.TestCase):
    def test_beijing_time(self):
        """时间口径钉死在北京时间，不受机器 TZ 影响。"""
        from datetime import timedelta
        from autoloop import clock

        self.assertEqual(clock.now().utcoffset(), timedelta(hours=8))
        self.assertTrue(clock.now_iso().endswith("+08:00"))
        # 旧库里存的 UTC 串，展示时要换算成北京时间
        self.assertEqual(clock.fmt("2026-11-06T05:12:00.000+00:00"), "2026-11-06 13:12")
        self.assertEqual(clock.fmt("", "%H:%M"), "")


class TestCron(unittest.TestCase):
    def test_match(self):
        dt = datetime(2026, 11, 4, 9, 30)  # 周三 09:30
        self.assertTrue(cron_matches("30 9 * * *", dt))
        self.assertTrue(cron_matches("*/15 * * * *", dt))   # 30 % 15 == 0
        self.assertTrue(cron_matches("30 9 * * 3", dt))     # 周三
        self.assertFalse(cron_matches("30 9 * * 1", dt))    # 周一不匹配
        self.assertFalse(cron_matches("0 9 * * *", dt))     # 分钟 0 不匹配 30
        with self.assertRaises(ValueError):
            cron_matches("bad expr", dt)

    def test_ranges_and_lists(self):
        dt = datetime(2026, 11, 5, 9, 0)   # 周四 09:00
        self.assertTrue(cron_matches("0 9 * * 1-5", dt))        # 工作日区间
        self.assertTrue(cron_matches("0 9 * * 1,2,3,4,5", dt))  # 逗号列表
        self.assertFalse(cron_matches("0 9 * * 6-7", dt))       # 周末区间
        self.assertTrue(cron_matches("0 9 1-10 * *", dt))       # 日区间
        self.assertTrue(cron_matches("0 9 * * *", dt))          # 整点
        self.assertTrue(cron_matches("*/10 * * * *", datetime(2026, 11, 5, 9, 20)))
        self.assertFalse(cron_matches("*/10 * * * *", datetime(2026, 11, 5, 9, 15)))


class TestKernelFlow(unittest.TestCase):
    def test_event_job_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            config, store, kernel = make_env(tmp)
            kernel.ingest_event(Event(type="demo.run", source="test", object="hello"))
            worker = Worker(kernel, config)
            self.assertTrue(worker.run_once())
            job = list(kernel.jobs.values())[0]
            self.assertEqual(job.status, "done")
            # 事件溯源：重建后状态一致
            k2 = Kernel(config, store)
            k2.reload_rules()
            self.assertEqual(len(k2.jobs), 1)
            store.close()

    def test_job_status_coverage(self):
        """Job 的 6 个状态都要通过真实入口跑到，不能只测常量和计数。"""
        from autoloop.kernel import JOB_STATUSES, Job
        from autoloop.protocol import Receipt

        with tempfile.TemporaryDirectory() as tmp:
            config, store, kernel = make_env(tmp)
            seen = set()

            def make_job(jid):
                job = Job(id=jid, rule="demo", agent="fake", cwd="", prompt="p",
                          event_id="e", etype="demo.run", object="state",
                          hop=1, status="queued")
                kernel._save_job(job)
                return job

            job = make_job("job_state_queued")
            seen.add(job.status)
            self.assertEqual(job.status, "queued")

            claimed = kernel.claim_job()
            self.assertEqual(claimed.id, job.id)
            seen.add(claimed.status)
            self.assertEqual(claimed.status, "running")

            summary = kernel.submit_receipt(Receipt(
                job_id=job.id, ask=[{"title": "继续吗", "options": ["继续", "停"]}]))
            seen.add(job.status)
            self.assertEqual(job.status, "waiting")

            new_job = kernel.answer_card(summary["card_ids"][0], 0)
            self.assertIsNotNone(new_job)
            seen.add(job.status)
            self.assertEqual(job.status, "done")
            kernel.stop_job(new_job.id)
            seen.add(new_job.status)
            self.assertEqual(new_job.status, "cancelled")

            failed = make_job("job_state_failed")
            self.assertEqual(kernel.claim_job().id, failed.id)
            kernel.submit_receipt(Receipt(
                job_id=failed.id, ok=False, error="boom"))
            seen.add(failed.status)
            self.assertEqual(failed.status, "failed")

            cancelled = make_job("job_state_cancelled")
            info_out, err = kernel.stop_job(cancelled.id)
            self.assertFalse(err)
            seen.add(cancelled.status)
            self.assertEqual(cancelled.status, "cancelled")

            self.assertEqual(seen, set(JOB_STATUSES), seen)
            store.close()

    def test_ask_card_and_answer(self):
        with tempfile.TemporaryDirectory() as tmp:
            config, store, kernel = make_env(tmp)
            marker = Path(tmp) / "summary.json"
            kernel.ingest_event(Event(type="demo.run", source="test", object="x"))
            worker = FakeAgentWorker(kernel, config, marker)
            worker.run_once()
            cards = kernel.open_cards()
            self.assertEqual(len(cards), 1)
            self.assertEqual(cards[0]["title"], "继续吗")
            job = kernel.jobs.get(cards[0]["job_id"])
            self.assertEqual(job.status, "waiting")  # 挂起零消耗：任务挂起等拍板
            prev_reply = (job.reply or "").strip()
            self.assertTrue(prev_reply, "上一轮应该有结论，续跑才能带上它")
            new_job = kernel.answer_card(cards[0]["id"], 0)
            self.assertIsNotNone(new_job)
            self.assertEqual(new_job.answer_of, cards[0]["id"])
            # 续跑任务必须知道「上一轮干了什么 + 用户怎么答 + 现在继续」
            self.assertIn("[上一轮你已完成的工作]", new_job.prompt)
            self.assertIn(prev_reply[:50], new_job.prompt)
            self.assertIn("[你上一轮问我的问题]", new_job.prompt)
            self.assertIn("[用户对我这个问题的回答]", new_job.prompt)
            self.assertIn("不要重复做", new_job.prompt)
            worker.run_once()
            self.assertEqual(kernel.jobs[new_job.id].status, "done")
            store.close()

    def test_hop_breaker(self):
        with tempfile.TemporaryDirectory() as tmp:
            config, store, kernel = make_env(tmp)
            ev = Event(type="demo.run", source="test", object="x", hop=MAX_HOPS + 1)
            made = kernel.ingest_event(ev)
            self.assertEqual(made, 0)
            self.assertEqual(len(kernel.jobs), 0)
            store.close()

    def test_instruction_data_separation(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, store, kernel = make_env(tmp)
            try:
                with self.assertRaises(ValueError):
                    Event.from_dict({"type": "evil", "cwd": "/etc", "data": {}})
                with self.assertRaises(ValueError):
                    Event.from_dict({"type": "evil", "agent": "root"})
            finally:
                store.close()

    def test_later_reschedule(self):
        from autoloop.kernel import Later
        with tempfile.TemporaryDirectory() as tmp:
            config, store, kernel = make_env(tmp)
            kernel.laters["l1"] = Later(id="l1", etype="demo.run", object="retry", at_ts=0.0)
            due = kernel.due_laters()
            self.assertEqual(len(due), 1)
            kernel.fire_later(due[0])
            self.assertTrue(any(j.object == "retry" for j in kernel.jobs.values()))
            store.close()

    def test_rule_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = make_home(tmp)
            (home / "rules.json").write_text(json.dumps({"rules": [
                {"name": "bad", "when": {}, "to": "x", "prompt": "p"}]}),
                encoding="utf-8")
            with self.assertRaises(ValueError):
                load_rules(home / "rules.json")

    def test_rule_event_matrix(self):
        """规则该不该处理某事件：把 when 的组合钉住。

        回归点：manual 只影响 try，绝不能挡住自己的 cron 事件。
        """
        from autoloop.config import Rule, When

        def rule(name, **when):
            return Rule(name=name, when=When(**when), to="t", prompt="p")

        cases = [
            ("cron 自己的事件", rule("hello", cron="* * * * *"),
             Event(type="cron.hello", object="hello", source="cron"), True),
            ("cron 别人的事件", rule("hello", cron="* * * * *"),
             Event(type="cron.other", object="other", source="cron"), False),
            ("cron + manual 自己的事件", rule("hello", cron="* * * * *", manual=True),
             Event(type="cron.hello", object="hello", source="cron"), True),
            ("仅 manual 遇 cron 事件", rule("hello", manual=True),
             Event(type="cron.hello", object="hello", source="cron"), False),
            ("sources 命中", rule("web", sources=["web"]),
             Event(type="push", object="o", source="web"), True),
            ("sources 不命中", rule("web", sources=["web"]),
             Event(type="push", object="o", source="cron"), False),
            ("types 通配", rule("pr", types=["pr.*"]),
             Event(type="pr.updated", object="o", source="github"), True),
            ("types 不命中", rule("pr", types=["pr.*"]),
             Event(type="issue.opened", object="o", source="github"), False),
        ]
        for label, r, ev, expect in cases:
            self.assertEqual(r.matches_event(ev), expect, label)

    def test_result_notice(self):
        """任务成功且 Agent 没主动 notice 时，正文结论要作为通知发出去。

        回归点：定时问候只发「任务完成」而不发问候内容，用户看不到结果。
        """
        from autoloop.kernel import Job
        from autoloop.protocol import Receipt

        with tempfile.TemporaryDirectory() as tmp:
            config, store, kernel = make_env(tmp)

            def new_job(jid):
                j = Job(id=jid, rule="hello", agent="a", cwd="", prompt="p",
                        event_id="e", etype="cron.hello", object="hello", hop=1,
                        status="running")
                kernel._save_job(j)
                return j

            s1 = kernel.submit_receipt(
                Receipt(job_id=new_job("job_1").id, reply="早上好，记得喝水"))
            results = [n for n in s1["notices"] if n["kind"] == "result"]
            self.assertEqual(len(results), 1, "成功任务没发结果通知")
            self.assertIn("早上好", results[0]["text"])
            self.assertEqual(results[0]["rule"], "hello")

            s2 = kernel.submit_receipt(Receipt(
                job_id=new_job("job_2").id,
                notice=["已发送问候和 dict 知识点"], reply="早上好，今天有 3 个待办"))
            kinds = [n["kind"] for n in s2["notices"]]
            self.assertEqual(kinds, ["result"], "有正文时不该再单独发 notice 摘要")
            self.assertIn("早上好", s2["notices"][0]["text"],
                          "通知正文应取正文结论，而不是「已发送…」这类执行摘要")
            self.assertNotIn("已发送问候", str(s2["notices"][0]["text"]))

            # 正文为空时才退回 notice
            s2b = kernel.submit_receipt(Receipt(
                job_id=new_job("job_2b").id, notice=["磁盘只剩 5%"]))
            self.assertEqual([n["kind"] for n in s2b["notices"]], ["notice"])
            self.assertIn("磁盘", s2b["notices"][0]["text"])

            s3 = kernel.submit_receipt(
                Receipt(job_id=new_job("job_3").id, ok=False, error="退出码 7", reply="正文"))
            self.assertEqual(s3["notices"], [], "失败任务不该发结果通知")
            store.close()

    def test_answer_closes_waiting_job(self):
        """回答卡片后，原任务必须收尾，不能留着 waiting。

        回归点：页面上显示「等拍板」，但拍板页只列 open 卡片，点进去是空的。
        """
        from autoloop.kernel import Job
        from autoloop.protocol import Receipt

        with tempfile.TemporaryDirectory() as tmp:
            config, store, kernel = make_env(tmp)
            job = Job(id="job_w", rule="asker", agent="a", cwd="", prompt="p",
                      event_id="e", etype="cron.asker", object="asker", hop=1,
                      status="running")
            kernel._save_job(job)
            summary = kernel.submit_receipt(Receipt(
                job_id=job.id,
                ask=[{"title": "选哪个", "options": ["A", "B"]}],
            ))
            card_id = summary["card_ids"][0]
            self.assertEqual(kernel.jobs[job.id].status, "waiting")

            new_job = kernel.answer_card(card_id, 0)
            self.assertIsNotNone(new_job)
            self.assertEqual(kernel.jobs[job.id].status, "done",
                             "回答后原任务仍停在 waiting")
            self.assertEqual(kernel.cards[card_id].status, "answered")
            store.close()

    def test_override_job(self):
        """页面干预：done / failed / requeue 都要真的改状态并收掉挂起卡片。"""
        from autoloop.kernel import Card, Job

        with tempfile.TemporaryDirectory() as tmp:
            config, store, kernel = make_env(tmp)

            def stuck(jid, status="waiting"):
                j = Job(id=jid, rule="r", agent="a", cwd="", prompt="p",
                        event_id="e", etype="cron.r", object="r", hop=1,
                        status=status)
                kernel._save_job(j)
                return j

            # waiting 任务标完成 → done，且名下 open 卡片一起关掉
            stuck("job_a")
            card = Card(id="card_x", job_id="job_a", title="t", text="",
                        options=[], key="answer")
            kernel.cards["card_x"] = card
            kernel._save_card(card)
            kernel.override_job("job_a", "done")
            self.assertEqual(kernel.jobs["job_a"].status, "done")
            self.assertEqual(kernel.cards["card_x"].status, "resolved",
                             "任务被标完成后，挂起卡片没收掉")

            # 已完成任务可以重跑 → 回到 queued，worker 会重新领活
            kernel.override_job("job_a", "requeue")
            self.assertEqual(kernel.jobs["job_a"].status, "queued")

            # 标失败要带原因
            kernel.override_job("job_a", "failed", "Agent 卡死")
            self.assertEqual(kernel.jobs["job_a"].status, "failed")
            self.assertIn("卡死", kernel.jobs["job_a"].error)

            # 运行中的任务不允许重跑（避免两个 worker 跑同一任务）
            stuck("job_b", "running")
            got, err = kernel.override_job("job_b", "requeue")
            self.assertIsNone(got)
            self.assertIn("running", err)

            # 未知操作被拒
            got, err = kernel.override_job("job_a", "whatever")
            self.assertIsNone(got)
            self.assertIn("不支持", err)

            # 不存在的任务
            got, err = kernel.override_job("job_zzz", "done")
            self.assertIsNone(got)
            self.assertIn("不存在", err)
            store.close()

    def test_heal_waiting(self):
        """重启自愈：waiting 但卡片都已经关掉的僵尸任务，启动时自动收尾。"""
        from autoloop.kernel import Job

        with tempfile.TemporaryDirectory() as tmp:
            config, store, kernel = make_env(tmp)
            zombie = Job(id="job_z", rule="r", agent="a", cwd="", prompt="p",
                         event_id="e", etype="cron.r", object="r", hop=1,
                         status="waiting")
            kernel._save_job(zombie)
            kernel.heal_waiting()
            self.assertEqual(kernel.jobs["job_z"].status, "done")
            store.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TriggerProvenanceTest(unittest.TestCase):
    """执行记录要能看出「具体是哪来的」：文件变化带变更类型和监控目录，外部推送带来源 IP/持有人。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = os.environ.get("AGENT_AUTOLOOP_HOME")
        self.home = Path(self.tmp.name) / "h"
        self.home.mkdir(parents=True)
        (self.home / "rules.json").write_text(json.dumps({"rules": [{
            "name": "fw", "when": {"sources": ["filewatch"], "dirs": ["/inbox", "/tmp/in"]},
            "agent": "fake", "prompt": "处理 {object} {changed}"}, {
            "name": "hp", "when": {"sources": ["http"], "types": ["ci.*"],
                                   "objects": ["repo-1"]},
            "agent": "fake", "prompt": "处理 {object}"}]}), encoding="utf-8")
        (self.home / "config.json").write_text(json.dumps({
            "agents": {"fake": {"use": "command",
                               "command": [sys.executable, "-c", "print('ok')"]}},
            "notify": []}), encoding="utf-8")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        self.kernel = Kernel(Config.load(self.home / "config.json"),
                             Store(self.home / "autoloop.db"))
        self.kernel.reload_rules()

    def tearDown(self):
        if self._old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old
        self.tmp.cleanup()

    def test_filewatch_job_keeps_changed_and_dirs(self):
        ev = Event(type="file.created", object="/inbox/a.log", source="filewatch",
                   data={"path": "/inbox/a.log", "changed": "created"})
        self.assertEqual(self.kernel.ingest_event(ev, source="filewatch"), 1)
        job = list(self.kernel.jobs.values())[0]
        self.assertEqual(job.changed, "created")
        self.assertEqual(job.watch, "/inbox、/tmp/in")
        self.assertEqual(job.object, "/inbox/a.log")

    def test_http_job_keeps_via(self):
        ev = Event(type="ci.build.failed", object="repo-1", source="http",
                   data={"url": "https://ci.example/1", "commit": "abc123"})
        self.kernel.ingest_event(ev, source="http", via={"ip": "10.0.0.5", "by": "ci"})
        job = list(self.kernel.jobs.values())[-1]
        self.assertEqual(job.via_ip, "10.0.0.5")
        self.assertEqual(job.via_by, "ci")
        self.assertEqual(job.watch, "", "外部推送不该写监控目录")
        self.assertEqual(job.data["url"], "https://ci.example/1", "投递的 data 要留住")
        self.assertEqual(job.data["commit"], "abc123")

    def test_object_outside_rule_scope_is_not_dispatched(self):
        ev = Event(type="ci.build.failed", object="evil-1", source="http")
        self.assertEqual(self.kernel.ingest_event(ev, source="http"), 0,
                         "规则没声明这个对象，就不该建任务")
        ev2 = Event(type="ci.build.failed", object="repo-1", source="http")
        self.assertEqual(self.kernel.ingest_event(ev2, source="http"), 1)

    def test_oversized_data_is_truncated_not_dropped(self):
        ev = Event(type="ci.build.failed", object="repo-1", source="http",
                   data={"blob": "x" * 5000})
        self.kernel.ingest_event(ev, source="http")
        job = list(self.kernel.jobs.values())[-1]
        self.assertTrue(job.data.get("_truncated"), "超长 data 要留预览，不能整个丢")
        self.assertLessEqual(len(job.data.get("preview", "")), 4000)


class SystemPromptConfigTest(unittest.TestCase):
    """系统提示词的配置加载：没配过用默认，显式空不追加，超长截断。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.path = self.home / "config.json"

    def tearDown(self):
        self.tmp.cleanup()

    def load(self, data):
        self.path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return Config.load(self.path).system_prompt

    def test_absent_uses_default(self):
        from autoloop.prompts import DEFAULT_SYSTEM_PROMPT
        self.assertEqual(self.load({"agents": {}}), DEFAULT_SYSTEM_PROMPT)

    def test_empty_disables_prompt(self):
        self.assertEqual(self.load({"agents": {}, "systemPrompt": ""}), "")

    def test_long_prompt_is_truncated(self):
        from autoloop.prompts import MAX_SYSTEM_PROMPT
        self.assertEqual(len(self.load({"agents": {}, "systemPrompt": "x" * 5000})),
                         MAX_SYSTEM_PROMPT)


class PromptTemplateConfigTest(unittest.TestCase):
    """四段任务模板：默认可用，合法自定义能加载，改坏回退默认。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config.json"

    def tearDown(self):
        self.tmp.cleanup()

    def load(self, data):
        self.path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return Config.load(self.path).prompt_templates

    def test_defaults_are_valid(self):
        from autoloop.prompts import DEFAULT_PROMPT_TEMPLATES, validate_prompt_template
        for key, text in DEFAULT_PROMPT_TEMPLATES.items():
            self.assertEqual(validate_prompt_template(key, text), "",
                             f"默认模板 {key} 自己就不合法")

    def test_valid_custom_template_loads(self):
        custom = "[自定义自动化纪律]\n先看事实再动手。"
        t = self.load({"agents": {}, "promptTemplates": {
            "automationDiscipline": custom}})
        self.assertEqual(t["automationDiscipline"], custom)
        self.assertEqual(set(t), {"contract", "automationDiscipline"})

    def test_broken_template_falls_back(self):
        t = self.load({"agents": {}, "promptTemplates": {
            "automationDiscipline": "{{unknown}}",
            "contract": "没有代码块标记"}})
        self.assertNotIn("{{unknown}}", t["automationDiscipline"])
        self.assertIn("agent-autoloop", t["contract"])
