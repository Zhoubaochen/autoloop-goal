"""并发：多个任务真的一起跑，并发数可参数化（页面能改、改完立即生效）。

以前 worker 是单线程串行的：领一条、同步等 agent 子进程结束、再领下一条。
配置里的 parallel 只是「同一对象允许几条在途」，不代表真并行——
所以一条 600 秒的任务会把后面所有规则的派发都堵住。
这里钉住三件事：
1. maxConcurrent=2 时，两个 0.8 秒的任务总耗时接近 0.8 秒（真并行）
2. maxConcurrent=1 时仍然是串行（默认行为不变）
3. 配置校验与页面接口：写错直接报错，改完立即对 worker 生效
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop.config import (Config, DEFAULT_MAX_CONCURRENT,  # noqa: E402
                             MAX_CONCURRENT_LIMIT, _max_concurrent,
                             save_config_value)
from autoloop.kernel import Kernel  # noqa: E402
from autoloop.protocol import Event  # noqa: E402
from autoloop.store import Store  # noqa: E402
from autoloop.worker import Worker  # noqa: E402

# 慢任务：睡 0.8 秒再输出，用来量「是不是真的同时在跑」
SLOW = ["python3", "-c", "import time;time.sleep(0.8);print('ok')"]

RULES = json.dumps({"rules": [
    {"name": "ra", "when": {"sources": ["http"], "types": ["a.*"]},
     "to": "t", "prompt": "p", "agent": "slow"},
    {"name": "rb", "when": {"sources": ["http"], "types": ["b.*"]},
     "to": "t", "prompt": "p", "agent": "slow"},
]})


class TestConcurrent(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / "rules.json").write_text(RULES, encoding="utf-8")
        self._old_home = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        self._old_proto = os.environ.get("AGENT_AUTOLOOP_PROTOCOL")
        os.environ["AGENT_AUTOLOOP_PROTOCOL"] = "off"   # 不跑格式修复轮，免得干扰计时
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
        if self._old_proto is None:
            os.environ.pop("AGENT_AUTOLOOP_PROTOCOL", None)
        else:
            os.environ["AGENT_AUTOLOOP_PROTOCOL"] = self._old_proto
        self._tmp.cleanup()

    # ---------- 工具 ----------

    def _env(self, n: int):
        cfg = Config(agents={"slow": {"use": "command", "command": SLOW, "timeout": 30}},
                     notify=[], env={}, protocol={"mode": "off"}, max_concurrent=n)
        store = Store(self.home / "c.db")
        self._stores.append(store)
        kernel = Kernel(cfg, store)
        kernel.reload_rules()
        worker = Worker(kernel, cfg, poll=0.05)
        return cfg, kernel, worker

    def _queue_two(self, kernel) -> list[str]:
        """造两条待跑任务（落到 queued），返回 job id。"""
        ids = []
        kernel.ingest_event(Event(type="a.start", object="x", source="http"))
        kernel.ingest_event(Event(type="b.start", object="y", source="http"))
        ids = [j.id for j in kernel.jobs.values() if j.status == "queued"]
        self.assertEqual(len(ids), 2, "两条事件没有各自建出待跑任务")
        return ids

    def _settled(self, kernel) -> bool:
        """没有 queued / running 就算都跑完了（比看 inflight 稳，避开线程启动的竞态）。"""
        return not any(j.status in ("queued", "running") for j in kernel.jobs.values())

    def _run_until_idle(self, worker, kernel, timeout=10.0) -> float:
        t0 = time.time()
        worker._stop = False
        t = threading.Thread(target=worker.loop, daemon=True)
        t.start()
        try:
            while time.time() - t0 < timeout:
                if self._settled(kernel):
                    break
                time.sleep(0.02)
            self.assertTrue(self._settled(kernel),
                            "任务没在限定时间内跑完: "
                            + str([(j.id, j.status) for j in kernel.jobs.values()]))
        finally:
            worker.wait_idle(2)
            worker._stop = True
            t.join(timeout=2)
        return time.time() - t0

    # ---------- 真并行 ----------

    def test_two_tasks_run_in_parallel(self):
        """并发数 2：两个任务同时跑，总耗时应当接近单个任务的耗时。"""
        cfg, kernel, worker = self._env(2)
        ids = self._queue_two(kernel)
        took = self._run_until_idle(worker, kernel)
        for i in ids:
            self.assertEqual(kernel.jobs[i].status, "done", f"任务 {i} 没跑完")
        self.assertLess(took, 1.4,
                        f"两个 0.8 秒的任务花了 {took:.2f}s，说明还是串行在跑")

    def test_one_at_a_time_when_limit_is_one(self):
        """并发数 1：保持原来的串行语义，两个任务耗时相加。"""
        cfg, kernel, worker = self._env(1)
        ids = self._queue_two(kernel)
        took = self._run_until_idle(worker, kernel)
        for i in ids:
            self.assertEqual(kernel.jobs[i].status, "done")
        self.assertGreater(took, 1.5,
                           f"并发数 1 却只花 {took:.2f}s，说明没有按上限收口")

    def test_inflight_never_exceeds_limit(self):
        """跑的过程中在跑数不能超过上限（上限是硬约束，不是建议）。"""
        cfg, kernel, worker = self._env(2)
        self._queue_two(kernel)
        peak = 0
        t0 = time.time()
        worker._stop = False
        t = threading.Thread(target=worker.loop, daemon=True)
        t.start()
        try:
            while time.time() - t0 < 5 and not self._settled(kernel):
                peak = max(peak, worker.inflight())
                time.sleep(0.01)
            self.assertTrue(self._settled(kernel), "任务没在限定时间内跑完")
        finally:
            worker._stop = True
            t.join(timeout=2)
        self.assertLessEqual(peak, 2, f"在跑数达到 {peak}，超过了配置的上限 2")

    def test_thread_crash_marks_job_failed(self):
        """并发线程里抛异常也要把任务判失败，不能永远挂在 running。"""
        cfg, kernel, worker = self._env(2)
        ids = self._queue_two(kernel)
        # 让 agent 配置坏掉：命令拼装直接抛异常
        cfg.agents["slow"] = {"use": "command", "command": [], "timeout": 5}
        self._run_until_idle(worker, kernel)
        for i in ids:
            self.assertIn(kernel.jobs[i].status, ("failed", "done"),
                          f"任务 {i} 还挂在 {kernel.jobs[i].status}")

    # ---------- 配置与页面 ----------

    def test_max_concurrent_validation(self):
        self.assertEqual(_max_concurrent(None), DEFAULT_MAX_CONCURRENT)
        self.assertEqual(_max_concurrent("3"), 3)
        for bad in (0, -2, MAX_CONCURRENT_LIMIT + 1, "abc"):
            with self.assertRaises(ValueError):
                _max_concurrent(bad)

    def test_web_config_updates_and_takes_effect(self):
        """页面改并发数：落盘 + 内存立即生效 + 越界被拒。"""
        try:
            from flask import Flask  # noqa: F401
        except ImportError:
            self.skipTest("没装 flask，跳过页面接口用例")
        from autoloop.webapp import create_app

        cfg, kernel, worker = self._env(2)

        class Src:            # create_app 只依赖 source.kernel
            def __init__(self, kernel):
                self.kernel = kernel

        app = create_app(Src(kernel))
        client = app.test_client()

        r = client.get("/api/config")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertEqual(body["maxConcurrent"], 2)
        # 系统参数页要展示内置否定词，接口必须和 kernel 用同一份表
        self.assertIn("否", body["negativeBuiltin"])
        self.assertIn("放弃", body["negativeBuiltin"])
        self.assertIn("reject", body["negativeBuiltin"])
        self.assertIn("[系统提示词", body["systemPrompt"])
        self.assertIn("[系统提示词", body["systemPromptDefault"])
        self.assertEqual(body["systemPromptLimit"], 4000)
        self.assertIn("contract", body["promptTemplates"])
        self.assertNotIn("goalTask", body["promptTemplatesDefault"])
        self.assertEqual(set(body["promptTemplateNames"]), {"contract", "automationDiscipline"})
        self.assertEqual(body["promptTemplateLimit"], 8000)

        r = client.post("/api/config", json={"systemPrompt": "[自定义系统提示词]\n先看事实。"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(kernel.config.system_prompt, "[自定义系统提示词]\n先看事实。")
        on_disk = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["systemPrompt"], "[自定义系统提示词]\n先看事实。")

        custom_tpl = "[自定义自动化纪律]\n先看事实再动手。"
        r = client.post("/api/config", json={"promptTemplates": {
            "automationDiscipline": custom_tpl}})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(kernel.config.prompt_templates["automationDiscipline"], custom_tpl)
        on_disk = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["promptTemplates"]["automationDiscipline"], custom_tpl)

        r = client.post("/api/config", json={"promptTemplates": {
            "goalTask": "只有目标：{{goal_name}}"}})
        self.assertEqual(r.status_code, 400, "旧目标模板已删除，不能再写回")
        r = client.post("/api/config", json={"promptTemplates": {
            "automationDiscipline": "{{unknown}}"}})
        self.assertEqual(r.status_code, 400, "未知变量应该被拒绝")

        r = client.post("/api/config", json={"systemPrompt": "x" * 4001})
        self.assertEqual(r.status_code, 400, "超长系统提示词应该被拒绝")

        r = client.post("/api/config", json={"systemPrompt": ""})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(kernel.config.system_prompt, "")
        on_disk = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["systemPrompt"], "", "清空后要落盘，重启不能复活默认")

        r = client.post("/api/config", json={"maxConcurrent": 4})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(kernel.config.max_concurrent, 4, "改完没有立即对 worker 生效")
        on_disk = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["maxConcurrent"], 4, "没有落盘，重启就丢了")

        r = client.post("/api/config", json={"maxConcurrent": 99})
        self.assertEqual(r.status_code, 400, "越界的并发数应该被拒绝")
        self.assertEqual(kernel.config.max_concurrent, 4, "被拒的改动不该生效")

    def test_save_config_keeps_other_keys(self):
        """改并发只能动这一个键，其它配置不能被冲掉。"""
        path = self.home / "config.json"
        path.write_text(json.dumps({"maxConcurrent": 1, "notify": ["desktop"],
                                    "retentionDays": 7}, ensure_ascii=False),
                        encoding="utf-8")
        save_config_value(self.home, "maxConcurrent", 3)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["maxConcurrent"], 3)
        self.assertEqual(data["notify"], ["desktop"])
        self.assertEqual(data["retentionDays"], 7)


if __name__ == "__main__":
    unittest.main(verbosity=2)
