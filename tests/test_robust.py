"""健壮性排查：把「状态流转 / 重启 / 重复投递 / 并发」这些拼接处钉住。

这些用例来自一轮系统性排查，专门覆盖以前没测过、一旦出错用户就会看到的路径：
- 同一事件重复投递会不会重复跑 Agent
- 进程被杀后 running 任务会不会永久卡住
- 一轮里问多个问题时，答一个会不会把其它的丢掉
- hub 同一分钟重启两次会不会把定时任务跑两遍
- 重启后内存状态与库里是否一致
- 文件监听是否真的会发事件

跑法：python3 tests/test_robust.py   （也会被 unittest discover 收进去）
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop import clock  # noqa: E402
from autoloop.config import Config, Rule, When, cron_matches  # noqa: E402
from autoloop.kernel import Job, Kernel  # noqa: E402
from autoloop.protocol import Event, Receipt  # noqa: E402
from autoloop.store import Store  # noqa: E402


class TestRobust(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / "rules.json").write_text('{"rules":[]}', encoding="utf-8")
        self._old_home = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        self._stores: list[Store] = []

    def tearDown(self):
        for s in self._stores:
            try:
                s.close()
            except Exception:
                pass
        if self._old_home is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old_home
        self._tmp.cleanup()

    # ---------- 工具 ----------

    def env(self, db="test.db"):
        config = Config(
            agents={"fake": {"use": "command",
                             "command": [sys.executable, "-c", "print('done')"]}},
            notify=[], env={},
        )
        store = Store(self.home / db)
        self._stores.append(store)
        kernel = Kernel(config, store)
        return config, store, kernel

    def set_rules(self, kernel, *rules):
        """规则走文件：ingest_event 内部会 reload_rules，直接改内存会被覆盖。"""
        (self.home / "rules.json").write_text(
            json.dumps({"rules": list(rules)}, ensure_ascii=False), encoding="utf-8")
        kernel.reload_rules()

    @staticmethod
    def job(jid, status="running", **kw):
        base = dict(id=jid, rule="demo", agent="fake", cwd="", prompt="p",
                    event_id="e", etype="demo.start", object="o", hop=1,
                    status=status)
        base.update(kw)
        return Job(**base)

    # ---------- 重复投递 ----------

    def test_duplicate_event_ignored(self):
        config, store, kernel = self.env()
        self.set_rules(kernel, {"name": "demo", "when": {"sources": ["http"], "types": ["demo.*"]},
                                "to": "t", "prompt": "p", "agent": "fake"})
        ev = Event(type="demo.start", object="o", source="http")
        self.assertEqual(kernel.ingest_event(ev), 1)
        # 同一个 Event 对象（同 id）再投一次：不许再建任务
        self.assertEqual(kernel.ingest_event(ev), 0, "重复事件又建了任务")
        self.assertEqual(len(kernel.jobs), 1)
        # 不同 id 的正常事件照常派发
        self.assertEqual(
            kernel.ingest_event(Event(type="demo.start", object="o2", source="http")), 1)

    def test_max_hops_circuit_breaker(self):
        config, store, kernel = self.env()
        self.set_rules(kernel, {"name": "demo", "when": {"sources": ["http"], "types": ["demo.*"]},
                                "to": "t", "prompt": "p", "agent": "fake"})
        self.assertEqual(
            kernel.ingest_event(Event(type="demo.start", object="o", hop=9, source="http")), 0)
        self.assertEqual(len(kernel.jobs), 0)
        self.assertEqual(
            kernel.ingest_event(Event(type="demo.start", object="o", hop=8, source="http")), 1)

    # ---------- 重启自愈 ----------

    def test_stale_running_requeued(self):
        """被 kill 时停在 running 的任务，重启后要重新排队，不能永久卡住。"""
        store = Store(self.home / "test.db")
        self._stores.append(store)
        old = (clock.now() - timedelta(minutes=40)).isoformat()
        store.append("job", {
            "id": "job_old", "rule": "demo", "agent": "fake", "prompt": "p",
            "cwd": "", "event_id": "e", "etype": "demo.start", "object": "o",
            "hop": 1, "status": "running", "created": old, "updated": old,
            "error": "", "reply": "", "ts": old,
        })
        fresh = (clock.now() - timedelta(minutes=3)).isoformat()
        store.append("job", {
            "id": "job_fresh", "rule": "demo", "agent": "fake", "prompt": "p",
            "cwd": "", "event_id": "e2", "etype": "demo.start", "object": "o",
            "hop": 1, "status": "running", "created": fresh, "updated": fresh,
            "error": "", "reply": "", "ts": fresh,
        })
        config = Config(agents={}, notify=[], env={})
        kernel = Kernel(config, store)   # 构造时会自愈
        self.assertEqual(kernel.jobs["job_old"].status, "queued", "旧 running 没被重新排队")
        self.assertIn("重新排队", kernel.jobs["job_old"].error)
        self.assertEqual(kernel.jobs["job_fresh"].status, "running",
                         "刚刚还在跑的任务被误重置了")

    def test_restart_reclaims_dead_running_immediately(self):
        """服务被关掉后重启：running 任务要**立刻**回队列，不能等 30 分钟。

        更关键的是它不能继续占并发额度，否则这个对象的新事件全被拒——
        用户看到的就是「重启后不处理新的了」。
        """
        from autoloop.kernel import _pid_start, Kernel

        store = Store(self.home / "test.db")
        self._stores.append(store)
        now = clock.now().isoformat()
        dead_owner = f"999999@{__import__('socket').gethostname()}@0"
        store.append("job", {
            "id": "job_dead", "rule": "demo", "agent": "fake", "prompt": "p",
            "cwd": "", "event_id": "e", "etype": "demo.start", "object": "o",
            "hop": 1, "status": "running", "created": now, "updated": now,
            "error": "", "reply": "", "payload": "", "locked": False,
            "owner": dead_owner, "ts": now,
        })
        store.append("job", {
            "id": "job_alive", "rule": "demo", "agent": "fake", "prompt": "p",
            "cwd": "", "event_id": "e2", "etype": "demo.start", "object": "o",
            "hop": 1, "status": "running", "created": now, "updated": now,
            "error": "", "reply": "", "locked": False,
            "owner": Kernel._owner_tag(), "ts": now,
        })
        config = Config(agents={}, notify=[], env={})
        kernel = Kernel(config, store)
        self.assertEqual(kernel.jobs["job_dead"].status, "queued",
                         "领活进程已退出的 running 没被立刻回收")
        self.assertIn("重新排队", kernel.jobs["job_dead"].error)
        self.assertEqual(kernel.jobs["job_alive"].status, "running",
                         "另一个还活着的进程在跑，不该抢回来")

    def test_zombie_running_does_not_block_new_events(self):
        """僵尸 running 不能占并发额度，否则新事件永远派发不出去。"""
        config, store, kernel = self.env()
        self.set_rules(kernel, {"name": "demo",
                                "when": {"sources": ["http"], "types": ["demo.*"]},
                                "to": "t", "prompt": "p", "agent": "fake",
                                "parallel": 1})
        dead_owner = f"999999@{__import__('socket').gethostname()}@0"
        job = self.job("job_z", status="running")
        job.owner = dead_owner
        kernel._save_job(job)

        self.assertEqual(
            kernel.ingest_event(Event(type="demo.start", object="same", source="http")), 1,
            "僵尸 running 占满了并发额度，新事件被拒")

    def test_owner_cleared_when_job_finishes(self):
        """owner 只代表「谁在跑」；任务结束后必须清掉，否则重启自愈/重跑会误判。"""
        config, store, kernel = self.env()
        job = self.job("job_own", status="running")
        job.owner = "123@host@1"
        kernel._save_job(job)
        self.assertEqual(kernel.jobs["job_own"].owner, "123@host@1")

        kernel.override_job("job_own", "failed", "卡住了")
        self.assertEqual(kernel.jobs["job_own"].owner, "",
                         "任务结束了 owner 还留着，会被当成进程还在跑")
        # 结束的任务必须能正常重跑
        j, err = kernel.override_job("job_own", "requeue")
        self.assertEqual(err, "")
        self.assertEqual(kernel.jobs["job_own"].status, "queued")

    def test_replay_consistency(self):
        """完成一条任务后重开内核，状态、回复、卡片都必须还在。"""
        config, store, kernel = self.env()
        kernel._save_job(self.job("job_1"))
        kernel.submit_receipt(Receipt(job_id="job_1", reply="干完了",
                                      output="干完了\n```agent-autoloop\n{}\n```",
                                      ask=[{"title": "继续吗", "options": ["是", "否"]}]))
        card_id = list(kernel.cards)[0]
        follow = kernel.answer_card(card_id, 0)

        config2, store2, kernel2 = self.env(db="test.db")   # 重新打开同一个库
        self.assertEqual(kernel2.jobs["job_1"].status, "done")
        self.assertIn("干完了", kernel2.jobs["job_1"].reply)
        self.assertIn("agent-autoloop", kernel2.jobs["job_1"].output,
                      "Agent 完整响应没随任务落库/重放")
        self.assertEqual(kernel2.cards[card_id].status, "answered")
        self.assertIsNotNone(kernel2.jobs.get(follow.id), "续跑任务没落库")

    # ---------- 多问题卡片 ----------

    def test_multi_ask_keeps_task_waiting_until_all_answered(self):
        config, store, kernel = self.env()
        kernel._save_job(self.job("job_m"))
        summary = kernel.submit_receipt(Receipt(job_id="job_m", ask=[
            {"title": "第一个问题", "options": ["A", "B"]},
            {"title": "第二个问题", "options": ["C", "D"]},
        ]))
        self.assertEqual(len(summary["card_ids"]), 2)
        first, second = summary["card_ids"]

        kernel.answer_card(first, 0)
        self.assertEqual(kernel.jobs["job_m"].status, "waiting",
                         "还有问题没答，任务不该提前收尾")
        self.assertEqual(kernel.cards[second].status, "open")
        # 此时拍板页仍有内容，不会出现「显示等拍板但页面空」
        self.assertTrue(any(c.status == "open" for c in kernel.cards.values()))

        kernel.answer_card(second, 1)
        self.assertEqual(kernel.jobs["job_m"].status, "done",
                         "全部答完后任务应收尾")
        self.assertFalse(any(c.status == "open" for c in kernel.cards.values()))

    # ---------- 并发与挂起 ----------

    def test_parallel_limit(self):
        config, store, kernel = self.env()
        self.set_rules(kernel, {"name": "demo", "when": {"sources": ["http"], "types": ["demo.*"]},
                                "to": "t", "prompt": "p", "agent": "fake",
                                "parallel": 1})
        self.assertEqual(kernel.ingest_event(Event(type="demo.a", object="same", source="http")), 1)
        self.assertEqual(kernel.ingest_event(Event(type="demo.b", object="same", source="http")), 0,
                         "同一对象超出并发上限还派发了")
        # 换对象即可派发
        self.assertEqual(kernel.ingest_event(Event(type="demo.a", object="other", source="http")), 1)

    def test_waiting_blocks_event_then_resumes(self):
        config, store, kernel = self.env()
        self.set_rules(kernel, {"name": "demo", "when": {"sources": ["http"], "types": ["demo.*"]},
                                "to": "t", "prompt": "p", "agent": "fake"})
        kernel._save_job(self.job("job_w", status="waiting"))
        self.assertEqual(kernel.ingest_event(Event(type="demo.start", object="o", source="http")), 0,
                         "有待拍板卡片时应当挂起")
        job = kernel.jobs["job_w"]
        job.status = "done"
        kernel._save_job(job)
        self.assertEqual(kernel.ingest_event(Event(type="demo.start", object="o", source="http")), 1,
                         "答题后应恢复派发")

    def test_override_requeue_closes_old_cards(self):
        """重跑一个 waiting 任务时，上一轮挂着的卡片必须关掉。

        否则任务回到 queued，卡片还挂在拍板页等人答，答了又会建一条
        与重跑重复的续跑任务。
        """
        from autoloop.kernel import Card

        config, store, kernel = self.env()
        kernel._save_job(self.job("job_r", status="waiting"))
        card = Card(id="card_r", job_id="job_r", title="t", text="",
                    options=[], key="answer")
        kernel.cards["card_r"] = card
        kernel._save_card(card)

        kernel.override_job("job_r", "requeue")
        self.assertEqual(kernel.jobs["job_r"].status, "queued")
        self.assertEqual(kernel.cards["card_r"].status, "resolved",
                         "重跑后旧卡片还开着")

    def test_override_wins_over_late_agent_result(self):
        """手动标完成后，Agent 慢跑回来的结果不能把状态改回去。"""
        config, store, kernel = self.env()
        kernel._save_job(self.job("job_l"))
        kernel.override_job("job_l", "done")

        summary = kernel.submit_receipt(Receipt(
            job_id="job_l", reply="我跑完了",
            ask=[{"title": "还要继续吗", "options": ["是", "否"]}]))
        self.assertEqual(kernel.jobs["job_l"].status, "done",
                         "Agent 晚到结果把用户手动定的状态覆盖了")
        self.assertEqual(summary["card_ids"], [], "被干预的任务不该再建卡片")
        self.assertEqual(summary["notices"], [], "被干预的任务不该再发通知")
        self.assertIn("我跑完了", kernel.jobs["job_l"].reply, "回复本身要留着可查")

    def test_repeat_ask_carries_prior_answer(self):
        """Agent 又把答过的问题问一遍时，卡片上要带上次的回答。

        否则用户答完看到一张一模一样的新卡片，会以为自己的回复没生效。
        """
        config, store, kernel = self.env()
        kernel._save_job(self.job("job_q1", status="running"))
        summary = kernel.submit_receipt(Receipt(job_id="job_q1", reply="两个方案",
                                                ask=[{"title": "选哪个方案",
                                                      "options": ["A", "B"]}]))
        card_id = summary["card_ids"][0]
        kernel.answer_card(card_id, 1)

        kernel._save_job(self.job("job_q2", status="running"))
        s2 = kernel.submit_receipt(Receipt(job_id="job_q2", reply="又想了想",
                                           ask=[{"title": "选哪个方案",
                                                 "options": ["A", "B"]}]))
        new_card = kernel.cards[s2["card_ids"][0]]
        self.assertIn("此前已答过", new_card.text,
                      "重复提问没把上次回答带到卡片上")
        self.assertIn("B", new_card.text)

    def test_answer_makes_followup_job_with_context(self):
        """答完必须有续跑任务，而且提示词里带着上一轮结论和用户回答。"""
        config, store, kernel = self.env()
        kernel._save_job(self.job("job_a", status="running",
                                  prompt="帮我挑个方案"))
        summary = kernel.submit_receipt(Receipt(
            job_id="job_a", reply="上一轮已经列了两个方案，等你选",
            ask=[{"title": "选哪个", "options": ["A 方案", "B 方案"]}]))
        card_id = summary["card_ids"][0]
        new_job = kernel.answer_card(card_id, 1)
        self.assertIsNotNone(new_job, "答完没有生成续跑任务")
        self.assertEqual(new_job.answer_of, card_id)
        self.assertEqual(new_job.status, "queued", "续跑任务没进队列，不会被 worker 执行")
        self.assertIn("[上一轮你已完成的工作]", new_job.prompt)
        self.assertIn("上一轮已经列了两个方案", new_job.prompt)
        self.assertIn("[你上一轮问我的问题]", new_job.prompt)
        self.assertIn("[用户对我这个问题的回答]", new_job.prompt)
        self.assertIn("B 方案", new_job.prompt)
        self.assertIn("不要再问同一个问题", new_job.prompt)

    # ---------- 定时源重启 ----------

    def test_cron_no_duplicate_after_restart(self):
        """同一分钟内重启 hub，不能让定时任务再跑一遍。"""
        from autoloop.sources.cron import CronSource

        config, store, kernel = self.env()
        self.set_rules(kernel, {"name": "hello", "when": {"cron": "* * * * *"},
                                "to": "t", "prompt": "p", "agent": "fake"})
        now = clock.now()
        self.assertEqual(
            kernel.ingest_event(Event(type="cron.hello", object="hello", source="cron")), 1)

        src = CronSource(kernel, config)
        self.assertEqual(src._last_minute, now.strftime("%Y-%m-%d %H:%M"),
                         "没从事实日志恢复上次运行的分钟")
        before = len(kernel.jobs)
        src._tick()     # 同一分钟，应当跳过
        self.assertEqual(len(kernel.jobs), before, "同一分钟内重复触发了定时任务")

    # ---------- 文件监听 ----------

    def test_filewatch_emits_event(self):
        from autoloop.sources.filewatch import FilewatchSource

        config, store, kernel = self.env()
        watch = self.home / "watch"
        watch.mkdir()
        self.set_rules(kernel, {"name": "files",
                                "when": {"sources": ["filewatch"],
                                         "dirs": [str(watch)],
                                         "types": ["file.changed"]},
                                "to": "t", "prompt": "p", "agent": "fake"})
        src = FilewatchSource(kernel, config, {"dir": str(watch), "interval": 1})
        src.start()
        try:
            (watch / "a.txt").write_text("hello", encoding="utf-8")
            deadline = time.time() + 10
            while time.time() < deadline:
                if any(j.rule == "files" for j in kernel.jobs.values()):
                    break
                time.sleep(0.4)
            self.assertTrue(any(j.rule == "files" for j in kernel.jobs.values()),
                            "文件变化了但没发事件")
        finally:
            src.stop()

    # ---------- cron 边界 ----------

    def test_cron_boundaries(self):
        self.assertTrue(cron_matches("0 0 31 * *", datetime(2026, 1, 31)))
        self.assertFalse(cron_matches("0 0 31 * *", datetime(2026, 2, 28)),
                         "2 月 28 号不该命中「每月 31 号」")
        self.assertTrue(cron_matches("0 9 * * 0", datetime(2026, 11, 8, 9, 0)))   # 周日
        self.assertFalse(cron_matches("0 9 * * 0", datetime(2026, 11, 9, 9, 0)))  # 周一
        self.assertTrue(cron_matches("*/10 * * * *", datetime(2026, 1, 1, 0, 40)))
        self.assertFalse(cron_matches("*/10 * * * *", datetime(2026, 1, 1, 0, 41)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
