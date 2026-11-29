"""定时事件源：按规则 when.cron 每分钟检查一次，命中则发事件。

去重：同一分钟同一规则只发一次（记录 last key）。
"""

from __future__ import annotations

import threading
import time
from ..clock import now as bj_now

from ..config import cron_matches
from ..log import debug, exc, warn
from ..protocol import Event


class CronSource:
    def __init__(self, kernel, config, spec=None, poll=15.0):
        self.kernel = kernel
        self.config = config
        self.poll = poll
        self._stop = False
        self._thread = None
        # 从事实日志恢复「上一次已经跑过的分钟」：hub 在同一分钟内重启两次时，
        # 不会把已经跑过的定时任务再跑一遍。
        self._last_minute = self._last_cron_minute()

    def _last_cron_minute(self) -> str:
        from .. import clock
        minutes = []
        for ev in self.kernel.events.values():
            if not str(ev.get("type", "")).startswith("cron."):
                continue
            dt = clock.parse(ev.get("ts", ""))
            if dt:
                minutes.append(dt.strftime("%Y-%m-%d %H:%M"))
        return max(minutes) if minutes else ""

    def start(self):
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="cron-source")
        self._thread.start()

    def stop(self):
        self._stop = True

    def _loop(self):
        while not self._stop:
            try:
                self._tick()
            except Exception:
                exc("cron", "定时检查异常（已跳过本轮，继续运行）")
            time.sleep(self.poll)

    def _tick(self):
        now = bj_now()
        key = now.strftime("%Y-%m-%d %H:%M")
        if key == self._last_minute:
            return
        self._last_minute = key
        for rule in self.kernel.rules.values():
            if not rule.when.cron:
                continue
            if not getattr(rule, "enabled", True):
                continue        # 停用（置为无效）的规则这一轮不排期
            try:
                if cron_matches(rule.when.cron, now):
                    debug("cron", "命中规则", rule=rule.name, cron=rule.when.cron)
                    ev = Event(type=f"cron.{rule.name}", object=rule.name,
                               source="cron", data={})
                    self.kernel.ingest_event(ev, source="cron")
            except ValueError:
                warn("cron", "规则的 cron 表达式无法解析，该规则永远不会触发",
                     rule=rule.name, cron=rule.when.cron)
