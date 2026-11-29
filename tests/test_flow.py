"""全链路流程巡检：把用户真实使用的整条链路串起来跑一遍。

单元测试按功能点散着测，容易漏「拼接处」；这个文件专门按用户操作顺序走：
规则 → 事件 → 任务 → Agent → 拍板卡片 → 回答 → 续跑 → 关闭 → 强制结束 → 重启，
每一步都断言状态，保证流程是连通的，而不是各段各自能跑。

跑法：python3 tests/test_flow.py  （也会被 unittest discover 收进去）
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop import clock  # noqa: E402
from autoloop.config import Config  # noqa: E402
from autoloop.kernel import Card, Job, Kernel  # noqa: E402
from autoloop.protocol import Event, Receipt  # noqa: E402
from autoloop.store import Store  # noqa: E402


class TestFlow(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / "rules.json").write_text('{"rules":[]}', encoding="utf-8")
        self._old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        self._stores: list[Store] = []

    def tearDown(self):
        for s in self._stores:
            try:
                s.close()
            except Exception:
                pass
        if self._old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old
        self._tmp.cleanup()

    def env(self, db="flow.db"):
        config = Config(agents={"a": {"use": "command",
                                       "command": [sys.executable, "-c", "print('ok')"],
                                       "timeout": 30}},
                        notify=[], env={})
        store = Store(self.home / db)
        self._stores.append(store)
        kernel = Kernel(config, store)
        return config, store, kernel

    def set_rules(self, kernel, *rules):
        (self.home / "rules.json").write_text(
            json.dumps({"rules": list(rules)}, ensure_ascii=False), encoding="utf-8")
        kernel.reload_rules()

    def job(self, jid, status="running", **kw):
        base = dict(id=jid, rule="demo", agent="a", cwd="", prompt="p",
                    event_id="e", etype="demo.start", object="o", hop=1,
                    status=status)
        base.update(kw)
        return Job(**base)

    # ---------- 主线：事件 → 拍板 → 回答 → 续跑 → 收尾 → 重启 ----------

    def test_full_chain_event_ask_answer_reply_restart(self):
        config, store, kernel = self.env()
        self.set_rules(kernel, {"name": "demo",
                                "when": {"sources": ["http"], "types": ["demo.*"]},
                                "to": "t", "prompt": "帮我挑方案", "agent": "a"})

        # 1. 事件进来 → 建任务
        self.assertEqual(kernel.ingest_event(
            Event(type="demo.start", object="o", source="http")), 1)
        job = [j for j in kernel.jobs.values() if j.rule == "demo"][0]
        self.assertEqual(job.status, "queued")

        # 2. worker 领活 → Agent 回报要拍板
        claimed = kernel.claim_job()
        self.assertEqual(claimed.id, job.id)
        self.assertTrue(claimed.owner, "领活没写 owner，重启后无法判断僵尸")
        summary = kernel.submit_receipt(Receipt(
            job_id=job.id, reply="列了两个方案，A 快 B 稳，等你选",
            ask=[{"title": "选哪个方案", "text": "A 快但糙", "options": ["A", "B"]}]))
        self.assertEqual(len(summary["card_ids"]), 1)
        self.assertEqual(kernel.jobs[job.id].status, "waiting")

        # 3. 用户回答 → 续跑任务，带上一轮结论
        card_id = summary["card_ids"][0]
        follow = kernel.answer_card(card_id, 1)
        self.assertIsNotNone(follow)
        self.assertEqual(kernel.jobs[job.id].status, "done", "全部答完原任务应收尾")
        self.assertIn("列了两个方案", follow.prompt)
        self.assertIn("B", follow.prompt)

        # 4. 续跑任务执行 → 完成
        claimed = kernel.claim_job()
        self.assertEqual(claimed.id, follow.id)
        s2 = kernel.submit_receipt(Receipt(job_id=follow.id, reply="按 B 方案做完了"))
        self.assertEqual(kernel.jobs[follow.id].status, "done")
        self.assertEqual([n["kind"] for n in s2["notices"]], ["result"])
        self.assertIn("按 B 方案做完了", s2["notices"][0]["text"])

        # 5. 重启后一切一致
        config2, store2, kernel2 = self.env(db="flow.db")
        self.assertEqual(kernel2.jobs[job.id].status, "done")
        self.assertEqual(kernel2.jobs[follow.id].status, "done")
        self.assertEqual(kernel2.cards[card_id].status, "answered")
        self.assertEqual(kernel2.cards[card_id].answer, "B")

    # ---------- 一轮多问题：答一个不收尾，关一个也不收尾 ----------

    def test_multi_ask_partial_answer_and_resolve(self):
        config, store, kernel = self.env()
        kernel._save_job(self.job("job_m"))
        summary = kernel.submit_receipt(Receipt(job_id="job_m", ask=[
            {"title": "问题一", "options": ["是", "否"]},
            {"title": "问题二", "options": ["是", "否"]},
            {"title": "问题三", "options": ["是", "否"]},
        ]))
        ids = summary["card_ids"]
        self.assertEqual(len(ids), 3)

        kernel.answer_card(ids[0], 0)
        self.assertEqual(kernel.jobs["job_m"].status, "waiting")

        # 关掉一张（不是答）：还有 open 卡片，任务必须继续等拍板
        self.assertTrue(kernel.resolve_card(ids[1], "不需要了"))
        self.assertEqual(kernel.jobs["job_m"].status, "waiting",
                         "还有没答的卡片，任务却提前收尾了")

        kernel.answer_card(ids[2], 1)
        self.assertEqual(kernel.jobs["job_m"].status, "done")
        self.assertFalse(any(c.status == "open" for c in kernel.cards.values()),
                         "任务已完成，还有卡片挂在拍板页")

    # ---------- 复查（later）：hop 必须递增，否则会无限复查 ----------

    def test_later_hop_increases_and_eventually_breaks(self):
        config, store, kernel = self.env()
        self.set_rules(kernel, {"name": "demo",
                                "when": {"sources": ["http", "later"],
                                         "types": ["demo.*"]},
                                "to": "t", "prompt": "p", "agent": "a"})
        kernel._save_job(self.job("job_l1", hop=1))
        kernel.submit_receipt(Receipt(job_id="job_l1", reply="ok", later=[10]))
        later = list(kernel.laters.values())[0]
        self.assertEqual(later.hop, 2, "复查跳数没递增，会无限复查")
        later.at_ts = 0          # 立刻到期
        kernel.fire_later(later)
        jobs = [j for j in kernel.jobs.values() if j.rule == "demo"]
        self.assertEqual(len(jobs), 2, f"复查事件没派发（jobs={[(j.id, j.status) for j in jobs]}）")
        self.assertEqual(jobs[1].hop, 2)

        # 复查任务再约复查：跳数继续涨，不会永远停在 2
        claimed = kernel.claim_job()
        kernel.submit_receipt(Receipt(job_id=claimed.id, reply="还是老样子",
                                      later=[10]))
        l2 = [l for l in kernel.laters.values() if l.id != later.id][0]
        self.assertEqual(l2.hop, 3, "第二轮复查跳数没继续递增")

        # 跳到第 9 跳必须熔断，不能无限复查下去
        kernel._save_job(self.job("job_deep", hop=8))
        kernel.submit_receipt(Receipt(job_id="job_deep", reply="ok", later=[10]))
        deep = [l for l in kernel.laters.values() if l.hop == 9][0]
        before = len([j for j in kernel.jobs.values() if j.rule == "demo"])
        deep.at_ts = 0
        kernel.fire_later(deep)
        after = len([j for j in kernel.jobs.values() if j.rule == "demo"])
        self.assertEqual(before, after, "第 9 跳复查还被派发了（熔断失效）")

    # ---------- 手动干预：运行中的任务能强制收尾 ----------

    def test_force_finish_running_job(self):
        config, store, kernel = self.env()
        kernel._save_job(self.job("job_run", status="running"))

        j, err = kernel.override_job("job_run", "done", "Agent 卡死，强制完成")
        self.assertEqual(err, "")
        self.assertEqual(kernel.jobs["job_run"].status, "done")
        self.assertTrue(kernel.jobs["job_run"].locked)

        # 晚到的回执：只记回复，不改状态
        kernel.submit_receipt(Receipt(job_id="job_run", reply="我跑完了",
                                      ask=[{"title": "还要继续吗"}]))
        self.assertEqual(kernel.jobs["job_run"].status, "done")
        self.assertIn("我跑完了", kernel.jobs["job_run"].reply)
        self.assertFalse(any(c.job_id == "job_run" for c in kernel.cards.values()))

    # ---------- 通知内容符合用户预期 ----------

    def test_notification_chain(self):
        config, store, kernel = self.env()
        kernel._save_job(self.job("job_n"))
        s1 = kernel.submit_receipt(Receipt(
            job_id="job_n", reply="需要你选一下",
            ask=[{"title": "选哪个", "options": ["A", "B"]}]))
        self.assertEqual([n["kind"] for n in s1["notices"]], ["ask"])

        kernel._save_job(self.job("job_n2"))
        s2 = kernel.submit_receipt(Receipt(
            job_id="job_n2", reply="早上好，今天有三件事",
            notice=["已发送问候"]))
        self.assertEqual([n["kind"] for n in s2["notices"]], ["result"])
        self.assertIn("早上好", s2["notices"][0]["text"])
        self.assertNotIn("已发送", s2["notices"][0]["text"])

        kernel._save_job(self.job("job_n3"))
        s3 = kernel.submit_receipt(Receipt(
            job_id="job_n3", ok=False, error="退出码 7", reply="半成品"))
        self.assertEqual(s3["notices"], [])


    # ---------- 触发方式：手动 / 自动要能在执行记录里分清 ----------
    def test_trigger_manual_vs_auto(self):
        """页面试跑标手动；定时/外部事件标自动；来源要能细分。"""
        _, _, k = self.env("trig.db")
        self.set_rules(k, {"name": "demo", "when": {"manual": True, "cron": "* * * * *"},
                          "agent": "a", "prompt": "x"})
        # 手动试跑
        self.assertEqual(k.trigger_manual("demo"), 1)
        job = [j for j in k.jobs.values() if j.trigger == "manual"][0]
        self.assertEqual(job.origin, "manual")
        job.status = "done"          # 让出并发额度，否则下一条会被 parallel 挡住

        # 定时事件（模拟 CronSource 投递）
        k.ingest_event(Event(type="cron.demo", object="demo", source="cron"), source="cron")
        auto = [j for j in k.jobs.values() if j.trigger == "auto"]
        self.assertEqual(len(auto), 1)
        self.assertEqual(auto[0].origin, "cron")

    def test_answer_job_is_manual(self):
        """答题后续跑要算手动，来源标 answer，用户一眼能看出这是他自己触发的。"""
        _, _, k = self.env("trig2.db")
        self.set_rules(k, {"name": "demo", "when": {"manual": True},
                          "agent": "a", "prompt": "x"})
        job = self.job("job_1", status="waiting", rule="demo")
        k.jobs[job.id] = job
        from autoloop.kernel import Card
        card = Card(id="card_1", job_id=job.id, title="继续吗", text="",
                    options=["继续"], key="answer")
        k.cards[card.id] = card
        new_job = k.answer_card(card.id, "继续")
        self.assertEqual(new_job.trigger, "manual")
        self.assertEqual(new_job.origin, "answer")

    def test_trigger_survives_replay(self):
        """重启后来源不能丢，否则执行记录分不清哪些是自己点的。"""
        _, store, k = self.env("trig3.db")
        self.set_rules(k, {"name": "demo", "when": {"manual": True},
                          "agent": "a", "prompt": "x"})
        k.trigger_manual("demo")
        store.close()
        self._stores.remove(store)
        _, _, k2 = self.env("trig3.db")
        j = list(k2.jobs.values())[0]
        self.assertEqual(j.trigger, "manual")
        self.assertEqual(j.origin, "manual")


    # ---------- iCode 角色：规则里选了 Code/Explore/General/QA，必须带到任务上 ----------
    def test_rule_agent_type_reaches_job(self):
        _, store, k = self.env("atype.db")
        self.set_rules(k, {"name": "demo", "when": {"manual": True}, "agent": "a",
                          "prompt": "x", "agentType": "explore", "cwd": str(self.home)})
        self.assertEqual(k.trigger_manual("demo"), 1)
        job = [j for j in k.jobs.values() if j.rule == "demo"][-1]
        self.assertEqual(job.agent_type, "Explore", "小写 explore 应规范成 Explore")
        self.assertEqual(job.cwd, str(self.home))
        # 落库后重放也要还在
        store.close()
        self._stores.remove(store)
        _, _, k2 = self.env("atype.db")
        self.assertEqual(k2.jobs[job.id].agent_type, "Explore")
        self.assertEqual(k2.jobs[job.id].cwd, str(self.home))

    def test_bad_agent_type_is_rejected(self):
        """写错角色必须报错，不能悄悄跑成默认 Code —— 用户会以为在用 Explore 只读。"""
        _, store, k = self.env("atype2.db")
        with self.assertRaises(ValueError) as cm:
            self.set_rules(k, {"name": "demo", "when": {"manual": True}, "agent": "a",
                              "prompt": "x", "agentType": "随便"})
        self.assertIn("agentType", str(cm.exception))

    def test_answer_job_keeps_agent_type(self):
        """续跑那一轮也得沿用同样的角色，别第二轮擅自换成 Code 去动文件。"""
        k, job, card = self._card_case(["继续", "暂停"], "atype3.db")
        job.agent_type = "General"
        j2 = k.answer_card(card.id, 0)
        self.assertEqual(j2.agent_type, "General")

    # ---------- 一条链：多次拍板的任务要能串起来，回答要留痕 ----------
    def test_chain_links_rounds_and_answers(self):
        k, job, card = self._card_case(["继续", "暂停"], "chain1.db")
        card.text = "下一步改配置"
        j2 = k.answer_card(card.id, 0)              # 第 1 轮答「继续」→ 第 2 轮
        self.assertEqual(k.root_of(j2), job.id, "续跑任务应挂在同一个根下")
        self.assertEqual(k.jobs[job.id].root_id, "", "根任务自己不存 root")

        from autoloop.kernel import Card
        c2 = Card(id="card_c2", job_id=j2.id, title="还要继续吗", text="",
                  options=["继续", "停"], key="answer")
        k.cards[c2.id] = c2
        j3 = k.answer_card(c2.id, 0)                # 第 2 轮再答一次 → 第 3 轮
        self.assertEqual(k.root_of(j3), job.id)

        chain = k.chain_of(j3.id)
        self.assertEqual(len(chain), 3, f"链应有 3 轮，实际 {len(chain)}")
        self.assertEqual([x["round"] for x in chain], [1, 2, 3])
        # 每轮都要能看见「问了什么 / 当时选了啥」
        self.assertEqual(chain[0]["questions"][0]["title"], "要继续吗")
        self.assertEqual(chain[0]["questions"][0]["answer"], "继续")
        self.assertEqual(chain[0]["questions"][0]["text"], "下一步改配置")
        self.assertEqual(chain[1]["questions"][0]["answer"], "继续")

    def test_chain_shows_full_response(self):
        """链里每一轮的响应要能看到完整内容（原来只给 300 字，等于被截断）。"""
        k, job, card = self._card_case(["继续", "暂停"], "chain3.db")
        long_reply = "第 1 轮结论：" + "细节" * 260          # 1307 字，远超 300
        k.jobs[job.id].reply = long_reply
        k.jobs[job.id].output = long_reply + "\n[末尾标记]"
        j2 = k.answer_card(card.id, 0)
        chain = k.chain_of(j2.id)
        self.assertEqual(chain[0]["reply"], long_reply, "链里的结论被截断了")
        self.assertEqual(chain[0]["output"], long_reply + "\n[末尾标记]",
                         "链里没有完整响应")
        self.assertEqual(chain[0]["reply_chars"], len(long_reply))
        self.assertEqual(chain[0]["output_chars"], len(long_reply) + len("\n[末尾标记]"))

    def test_long_output_survives_reload(self):
        """响应全文上限从 20k 提到 60k：iCode 长回复不能再被腰斩。"""
        _, store, k = self.env("long.db")
        self.set_rules(k, {"name": "demo", "when": {"manual": True},
                          "agent": "a", "prompt": "x"})
        job = self.job("job_long", status="done", rule="demo")
        job.reply = "结论"
        job.output = "长内容" * 10000                 # 30000 字
        k.jobs[job.id] = job
        k._save_job(job)
        store.close()
        self._stores.remove(store)
        _, _, k2 = self.env("long.db")
        self.assertEqual(len(k2.jobs["job_long"].output), 30000,
                         "长响应被截断了（重启后看到的应该是全文）")
        chain = k2.chain_of("job_long")
        self.assertEqual(chain[0]["output_chars"], 30000)

    def test_chain_survives_replay(self):
        """重启后链不能断：root_id 必须落库。"""
        _, store, k = self.env("chain2.db")
        self.set_rules(k, {"name": "demo", "when": {"manual": True},
                          "agent": "a", "prompt": "x"})
        job = self.job("job_root", status="waiting", rule="demo")
        k.jobs[job.id] = job
        from autoloop.kernel import Card
        card = Card(id="card_r", job_id=job.id, title="继续吗", text="",
                    options=["继续", "暂停"], key="answer")
        k.cards[card.id] = card
        j2 = k.answer_card(card.id, 0)
        store.close()
        self._stores.remove(store)
        _, _, k2 = self.env("chain2.db")
        self.assertEqual(k2.jobs[j2.id].root_id, "job_root")
        self.assertEqual(len(k2.chain_of(j2.id)), 2)


    # ---------- 回复的是序号（"0"/"1"）：必须换算成选项原文 ----------
    def test_string_index_becomes_option_text(self):
        """回复页/通知按钮传的是序号字符串，Agent 不能收到一个孤零零的 "1"。"""
        # 选项故意不用「暂停」：它现在算否定会直接收尾，测不到序号换算本身
        k, job, card = self._card_case(["继续", "调整方案"], "idx1.db")
        new_job = k.answer_card(card.id, "1")        # 字符串序号，老接口原样透传
        self.assertIsNotNone(new_job)
        self.assertEqual(card.answer, "调整方案", "卡片记录应存选项原文")
        self.assertIn("调整方案", new_job.prompt)
        self.assertNotIn("回答]\n1\n", new_job.prompt, "不能把序号当回答塞给 Agent")

    def test_pause_option_ends_job(self):
        """用户明确要求：选「暂停」也算否定，不起续跑任务。"""
        k, job, card = self._card_case(["继续", "暂停"], "idx1b.db")
        self.assertIsNone(k.answer_card(card.id, "1"))
        self.assertTrue(k.last_answer_closed)
        self.assertEqual(k.jobs["job_q"].status, "done")

    def test_followup_prompt_carries_the_question(self):
        """续跑任务必须能被 Agent 读懂：我问了什么、有哪些选项、你选的是哪个。"""
        k, job, card = self._card_case(["继续", "暂停"], "idx2.db")
        card.text = "下一步会改线上配置"
        new_job = k.answer_card(card.id, 0)
        p = new_job.prompt
        self.assertIn("[你上一轮问我的问题]", p)
        self.assertIn("要继续吗", p)                  # 标题
        self.assertIn("下一步会改线上配置", p)          # 说明
        self.assertIn("1. 继续", p)                    # 选项清单
        self.assertIn("2. 暂停", p)
        self.assertIn("用户选的就是这个", p)            # 选中项有标记
        self.assertIn("选项 1（共 2 个）：继续", p)      # 明确"回答的是哪个问题"

    def test_free_text_answer_is_marked(self):
        k, job, card = self._card_case(["继续", "暂停"], "idx3.db")
        new_job = k.answer_card(card.id, "我觉得先别改配置")
        self.assertIn("用户自由输入，不是选项", new_job.prompt)


    # ---------- 选否定选项：直接收尾，不再起续跑任务 ----------
    def _card_case(self, options, db):
        _, _, k = self.env(db)
        self.set_rules(k, {"name": "demo", "when": {"manual": True},
                          "agent": "a", "prompt": "x"})
        job = self.job("job_q", status="waiting", rule="demo")
        k.jobs[job.id] = job
        from autoloop.kernel import Card
        card = Card(id="card_q", job_id=job.id, title="要继续吗", text="",
                    options=options, key="answer")
        k.cards[card.id] = card
        return k, job, card

    def test_negative_answer_ends_without_new_job(self):
        k, job, card = self._card_case(["继续", "不用了"], "neg1.db")
        before = len(k.jobs)
        new_job = k.answer_card(card.id, 1)          # 选「不用了」
        self.assertIsNone(new_job, "选否定不该再建任务")
        self.assertTrue(k.last_answer_closed)
        self.assertEqual(len(k.jobs), before, "任务数不该变")
        self.assertEqual(k.jobs["job_q"].status, "done", "原任务应直接完成")
        self.assertEqual(card.status, "answered")

    def test_negative_answer_closes_other_cards(self):
        """同一轮问了好几件事，答一个「否」就都结束，不留僵尸卡片。"""
        k, job, card = self._card_case(["是", "否"], "neg2.db")
        from autoloop.kernel import Card
        other = Card(id="card_q2", job_id=job.id, title="另一个问题", text="",
                     options=["是", "否"], key="answer")
        k.cards[other.id] = other
        k.answer_card(card.id, 1)
        self.assertEqual(k.cards["card_q2"].status, "resolved")
        self.assertEqual(k.open_cards(), [])

    def test_positive_answer_still_continues(self):
        k, job, card = self._card_case(["继续", "不用了"], "pos1.db")
        new_job = k.answer_card(card.id, 0)          # 选「继续」
        self.assertFalse(k.last_answer_closed)
        self.assertIsNotNone(new_job)
        self.assertEqual(new_job.trigger, "manual")
        self.assertEqual(new_job.origin, "answer")

    def test_rate_card_and_rule_average(self):
        config, store, kernel = self.env()
        job = self.job("job_rate", rule="demo", prompt="初始提示词")
        kernel.jobs[job.id] = job
        card = Card(id="card_rate", job_id=job.id, title="准不准", text="",
                    key="answer", options=["继续"])
        kernel.cards[card.id] = card

        first = kernel.rate_card(card.id, 2, "补充发票号、审批人")
        self.assertEqual(first["score"], 2)
        self.assertEqual(first["prompt"], "初始提示词")
        self.assertEqual(kernel.card_view(card)["rating"]["score"], 2)
        self.assertEqual(kernel.rating_summary()["demo"], {"avg": 2.0, "count": 1})

        # 每次评分追加，不覆盖历史；规则平均分按所有评分记录计算
        kernel.rate_card(card.id, 5, "")
        self.assertEqual(len(card.ratings), 2)
        self.assertEqual(kernel.rating_summary()["demo"], {"avg": 3.5, "count": 2})
        self.assertEqual(kernel.chain_of(job.id)[0]["ratings"][-1]["score"], 5)

        with self.assertRaises(ValueError):
            kernel.rate_card(card.id, 9)

    def test_negative_words_matrix(self):
        from autoloop.kernel import is_negative_answer
        yes = ["否", "不用了", "取消", "算了", "no", "不继续", "不做了",
               "暂停", "暂缓", "稍后", "稍后再看"]
        # 「继续 / 同意」这类肯定回答，以及「不确定」这种犹豫，都不能当否定
        no = ["继续", "确定", "不确定", "是的", "继续推进", "同意"]
        for w in yes:
            self.assertTrue(is_negative_answer(w), f"{w} 应判为否定")
        for w in no:
            self.assertFalse(is_negative_answer(w), f"{w} 不该判为否定")


if __name__ == "__main__":
    unittest.main(verbosity=2)

