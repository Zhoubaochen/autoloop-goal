"""认证失败的限速。

挡两件事，都是审计里实测出来的：

1. 在线爆破。`/login` 和所有要口令的接口原来没有失败计数，20 次错口令全 401 没有 429；
   口令是随机串时破不了，但换成弱口令就等于没有锁。
2. CPU 放大。口令校验是 PBKDF2（新口令 600k 轮、约 120ms），未认证的人换个串刷一次就让
   服务端算一次。限速 + `security._gate_pbkdf2()` 的并发闸一起，才挡得住。

窗口用滑动计数（deque 存时间戳），不用固定窗口——固定窗口在边界上能翻倍刷。
键由调用方给（这里用客户端地址）：不做账号锁定，因为这个台子只有一个主口令，
锁了就是把自己锁在门外。
"""

from __future__ import annotations

import threading
import time
from collections import deque

FAIL_LIMIT = 20          # 窗口内允许的失败次数
FAIL_WINDOW = 300        # 窗口长度：5 分钟
MAX_KEYS = 4096          # 最多记多少个地址，超了清掉空/老的


class Limiter:
    def __init__(self, limit: int = FAIL_LIMIT, window: int = FAIL_WINDOW):
        self.limit = int(limit)
        self.window = int(window)
        self._lock = threading.Lock()
        self._hits: dict[str, deque] = {}
        self._last: dict[str, float] = {}

    def _trim(self, q: deque, now: float) -> None:
        while q and q[0] <= now - self.window:
            q.popleft()

    def retry_after(self, key: str) -> int:
        """还要等多少秒才允许再试；0 表示放行。只查不记。"""
        key = key or "-"
        now = time.time()
        with self._lock:
            q = self._hits.get(key)
            if not q:
                return 0
            self._trim(q, now)
            if len(q) < self.limit:
                return 0
            # 最早那次失败滚出窗口时才放行
            return max(1, int(q[0] + self.window - now) + 1)

    def fail(self, key: str) -> int:
        """记一次失败，返回剩余可试次数被用完后还要等多少秒（0 表示还能试）。"""
        key = key or "-"
        now = time.time()
        with self._lock:
            q = self._hits.get(key)
            if q is None:
                if len(self._hits) >= MAX_KEYS:
                    self._prune(now)
                q = deque()
                self._hits[key] = q
            self._trim(q, now)
            q.append(now)
            self._last[key] = now
            if len(q) >= self.limit:
                return max(1, int(q[0] + self.window - now) + 1)
            return 0

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key or "-", None)
            self._last.pop(key or "-", None)

    def _prune(self, now: float) -> None:
        for k, q in list(self._hits.items()):
            self._trim(q, now)
            if not q:
                self._hits.pop(k, None)
                self._last.pop(k, None)
        if len(self._hits) >= MAX_KEYS:
            # 还是满的：按最后一次失败时间淘汰最老的一半
            ordered = sorted(self._last.items(), key=lambda kv: kv[1])
            for k, _ in ordered[: max(1, len(ordered) // 2)]:
                self._hits.pop(k, None)
                self._last.pop(k, None)
