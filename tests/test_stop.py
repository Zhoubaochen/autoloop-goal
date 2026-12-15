"""手动停止 + 概览仪表盘统计。

以前任务跑起来只能等它自己结束（超时才收），用户想撤只能去命令行找 pid。
这里钉住：
1. 排队中的任务能停，停完不会被 worker 再领走；
2. 运行中的任务能停，子进程真的被终止，状态是「已停止」而不是「失败」；
3. 等拍板的任务能停，挂着的卡片一起关掉；
4. 已经结束的任务不能停（返回原因，不重复处理）；
5. 仪表盘统计：完成/失败/停止三类计数、成功率、按规则聚合都对得上。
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

from autoloop.config import Config  # noqa: E402
from autoloop.kernel import Kernel  # noqa: E402
from autoloop.protocol import Event  # noqa: E402
from autoloop.store import Store  # noqa: E402
from autoloop.worker import Worker  # noqa: E402

PY = sys.executable
SLEEP_SECONDS = 6   # 造耗时用的秒数；断言里的“该早于自然结束”都以它为基准
SLEEP = [PY, "-c", f"import time;time.sleep({SLEEP_SECONDS});print('done')"]
OK = [PY, "-c", "print('ok');print('```agent-autoloop');print('{\"reply\":\"ok\"}');print('```')"]
BAD = [PY, "-c", "import sys;print('boom',file=sys.stderr);sys.exit(2)"]
ASK = [PY, "-c",
       "print('请拍板');print('```agent-autoloop');"
       "print('{\"ask\":[{\"title\":\"继续吗\",\"options\":[\"继续\",\"暂停\"]}]}');print('```')"]

RULES = json.dumps({"rules": [
    {"name": "ra", "when": {"sources": ["http"], "types": ["a.*"]},
     "to": "t", "prompt": "p", "agent": "ok"},
    {"name": "rb", "when": {"sources": ["http"], "types": ["b.*"]},
     "to": "t", "prompt": "p", "agent": "bad"},
    {"name": "rc", "when": {"sources": ["http"], "types": ["c.*"]},
     "to": "t", "prompt": "p", "agent": "sleepy", "parallel": 2},
    {"name": "rd", "when": {"sources": ["http"], "types": ["d.*"]},
     "to": "t", "prompt": "p", "agent": "ask"},
]})


class TestStop(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / "rules.json").write_text(RULES, encoding="utf-8")
        self._old_home = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        self._stores: list[Store] = []
        self._workers: list[Worker] = []

    def tearDown(self):
        for w in self._workers:
            w._stop = True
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

    def _env(self, max_concurrent: int = 2):
        cfg = Config(agents={
            "ok": {"use": "command", "command": OK, "timeout": 20},
            "bad": {"use": "command", "command": BAD, "timeout": 20},
            "sleepy": {"use": "command", "command": SLEEP, "timeout": 20},
            "ask": {"use": "command", "command": ASK, "timeout": 20},
        }, notify=[], env={}, protocol={"mode": "auto"},
            max_concurrent=max_concurrent)
        store = Store(self.home / "s.db")
        self._stores.append(store)
        kernel = Kernel(cfg, store)
        kernel.reload_rules()
        worker = Worker(kernel, cfg, poll=0.05)
        self._workers.append(worker)
        return cfg, kernel, worker

    def _start_loop(self, worker) -> threading.Thread:
        worker._stop = False
        t = threading.Thread(target=worker.loop, daemon=True)
        t.start()
        return t

    def _wait_status(self, kernel, statuses, timeout: float = 8.0) -> bool:
        t0 = time.time()
        while time.time() - t0 < timeout:
            if any(j.status in statuses for j in kernel.jobs.values()):
                return True
            time.sleep(0.02)
        return False

    def _only_job(self, kernel):
        self.assertEqual(len(kernel.jobs), 1)
        return list(kernel.jobs.values())[0]

    # ---------- 排队中 ----------

    def test_queued_job_can_stop(self):
        """还没开始执行的任务，停止后直接收尾，worker 不会再领它。"""
        _, kernel, worker = self._env()
        kernel.ingest_event(Event(type="c.start", object="q1", source="http"))
        job = self._only_job(kernel)
        self.assertEqual(job.status, "queued")

        info, err = kernel.stop_job(job.id)
        self.assertEqual(err, "")
        self.assertFalse(info["stopping"])
        self.assertEqual(job.status, "cancelled")
        self.assertIn("手动停止", job.error)
        # 关键：不能被 worker 再领走
        self.assertIsNone(kernel.claim_job(), "已停止的任务被重新领走了")

    # ---------- 运行中 ----------

    def test_running_job_stop_kills_child(self):
        """在跑的 Agent 被终止：状态是已停止，不是失败，而且明显早于自然结束。"""
        _, kernel, worker = self._env()
        kernel.ingest_event(Event(type="c.start", object="r1", source="http"))
        job = self._only_job(kernel)
        self._start_loop(worker)
        self.assertTrue(self._wait_status(kernel, {"running"}), "任务没跑起来")

        t0 = time.time()
        info, err = kernel.stop_job(job.id)
        self.assertEqual(err, "")
        self.assertTrue(info["stopping"], "运行中的任务应当返回 stopping")

        self.assertTrue(self._wait_status(kernel, {"cancelled"}, timeout=10.0),
                        f"停止后状态没变成 cancelled: {job.status}")
        took = time.time() - t0
        # 只要求“明显早于自然结束”（任务本身要睡 SLEEP_SECONDS 秒），不卡死固定阈值：
        # 麒麟/慢盘/受限容器上 SIGTERM→SIGKILL 的回收会慢一拍，2.6 秒会误报。
        self.assertLess(took, SLEEP_SECONDS - 1.5,
                        f"停得太慢（{took:.1f}s，任务本身要跑 {SLEEP_SECONDS}s），"
                        "子进程可能没被终止")
        self.assertNotEqual(job.status, "failed", "停止被错当成失败")
        self.assertIn("手动停止", job.error)
        self.assertIn("已确认进程退出", job.error, "停止后没有确认进程组退出")
        self.assertTrue((job.data.get("stop") or {}).get("confirmed"),
                        "任务事实里没有留下停止已确认")

    def test_unconfirmed_stop_keeps_evidence(self):
        """真停了进程但没确认退出，任务可以收尾，但不能丢“未确认”证据。"""
        _, kernel, worker = self._env()
        kernel.ingest_event(Event(type="c.start", object="u1", source="http"))
        job = self._only_job(kernel)
        kernel.mark_cancelled(
            job, "用户手动停止（未确认进程退出：pid 999 仍存活）",
            stop_confirmed=False, stop_detail="pid 999 仍存活",
            pid=999, pgid=999)
        self.assertEqual(job.status, "cancelled")
        self.assertFalse(job.data["stop"]["confirmed"])
        self.assertEqual(job.data["stop"]["pid"], 999)
        self.assertIn("未确认", job.error)

    def test_stop_one_job_does_not_kill_another(self):
        """同时跑两条任务，只停其中一条，另一条的进程和结果必须不受影响。"""
        _, kernel, worker = self._env()
        kernel.ingest_event(Event(type="c.start", object="iso1", source="http"))
        kernel.ingest_event(Event(type="c.start", object="iso2", source="http"))
        self.assertEqual(len(kernel.jobs), 2)
        self._start_loop(worker)
        deadline = time.time() + 10
        while time.time() < deadline:
            if len([j for j in kernel.jobs.values() if j.status == "running"]) >= 2:
                break
            time.sleep(0.02)
        running = [j for j in kernel.jobs.values() if j.status == "running"]
        self.assertEqual(len(running), 2, f"两条没同时跑起来：{[j.status for j in kernel.jobs.values()]}")
        victim, survivor = running
        survivor_pid = survivor.pid
        self.assertGreater(survivor_pid, 0)

        info, err = kernel.stop_job(victim.id)
        self.assertEqual(err, "")
        self.assertTrue(info["stopping"])
        deadline = time.time() + 3
        while time.time() < deadline and victim.status != "cancelled":
            time.sleep(0.02)
        self.assertEqual(victim.status, "cancelled")
        self.assertIn("已确认进程退出", victim.error)
        self.assertTrue(survivor_pid and survivor.pid == survivor_pid,
                        "另一条任务的 PID 被换了")
        self.assertNotEqual(survivor.status, "cancelled", "停一条时误杀了另一条")
        from autoloop.platform import pid_alive
        # 慢机器上幸存任务可能在“停掉受害者”的过程中自己跑完了；那时进程当然不在了，
        # 不能因此判失败。只有它还在运行时，才要求进程活着。
        if survivor.status == "running":
            self.assertTrue(pid_alive(survivor_pid), "另一条任务的进程被误杀")

        deadline = time.time() + SLEEP_SECONDS + 10
        while time.time() < deadline and survivor.status != "done":
            time.sleep(0.05)
        self.assertEqual(survivor.status, "done", f"幸存任务没跑完：{survivor.status}")
        self.assertTrue(survivor.output or survivor.reply, "幸存任务没有结果")

    # ---------- 等拍板 ----------

    def test_waiting_job_stop_closes_cards(self):
        """等着回答的任务也能停，挂着的卡片会被关掉，不会留着点不动。"""
        _, kernel, worker = self._env()
        kernel.ingest_event(Event(type="d.start", object="w1", source="http"))
        self._start_loop(worker)
        self.assertTrue(self._wait_status(kernel, {"waiting"}, timeout=8.0),
                        "任务没进入等拍板状态")
        job = self._only_job(kernel)
        open_cards = [c for c in kernel.cards.values() if c.status == "open"]
        self.assertTrue(open_cards, "等拍板却没有卡片")

        info, err = kernel.stop_job(job.id)
        self.assertEqual(err, "")
        self.assertEqual(job.status, "cancelled")
        self.assertEqual([c for c in kernel.cards.values() if c.status == "open"], [],
                         "停止后卡片还是开着的")

    # ---------- 已结束 ----------

    def test_stop_finished_job_refused(self):
        _, kernel, worker = self._env()
        kernel.ingest_event(Event(type="a.start", object="f1", source="http"))
        self._start_loop(worker)
        job = self._only_job(kernel)
        self.assertTrue(self._wait_status(kernel, {"done"}, timeout=8.0), "任务没跑完")

        info, err = kernel.stop_job(job.id)
        self.assertTrue(err, "已完成的任务应当拒绝停止")
        self.assertEqual(job.status, "done", "状态被改坏了")

    # ---------- 页面接口 ----------

    def test_stop_api_and_dashboard(self):
        """/api/jobs/<id>/stop 与 /api/dashboard 一起验。"""
        try:
            import flask  # noqa: F401
        except ImportError:
            self.skipTest("没装 flask")
        from autoloop.sources.http import HttpSource
        from autoloop.webapp import create_app

        cfg, kernel, worker = self._env()
        client = create_app(HttpSource(kernel, cfg, {})).test_client()

        # 一条完成 + 一条失败 + 一条（排队中被停止）
        kernel.ingest_event(Event(type="a.start", object="d1", source="http"))
        kernel.ingest_event(Event(type="b.start", object="d2", source="http"))
        self._start_loop(worker)
        self._wait_status(kernel, {"done", "failed"}, timeout=8.0)
        time.sleep(0.3)
        kernel.ingest_event(Event(type="c.start", object="d3", source="http"))
        queued = [j for j in kernel.jobs.values() if j.status == "queued"]
        self.assertTrue(queued, "没有排队中的任务")
        r = client.post(f"/api/jobs/{queued[0].id}/stop")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        body = r.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["job"]["status"], "cancelled")

        # 已结束的再停：400
        done_job = [j for j in kernel.jobs.values() if j.status == "done"][0]
        r2 = client.post(f"/api/jobs/{done_job.id}/stop")
        self.assertEqual(r2.status_code, 400)

        # 仪表盘
        d = client.get("/api/dashboard?days=7").get_json()
        self.assertTrue(d["ok"])
        sm = d["summary"]
        self.assertGreaterEqual(sm["total"], 3)
        self.assertGreaterEqual(sm["done"], 1)
        self.assertGreaterEqual(sm["cancelled"], 1)
        self.assertGreaterEqual(sm["failed"], 1)
        self.assertTrue(0 <= sm["successRate"] <= 1)
        self.assertEqual(len(d["daily"]), 7)
        self.assertEqual(d["daily"][-1]["total"] >= 3, True, "今天的柱子应当有数据")
        rules = {r["rule"]: r for r in d["byRule"]}
        self.assertIn("rc", rules)
        self.assertEqual(d["statusCounts"]["cancelled"], 1)


if __name__ == "__main__":
    unittest.main()
