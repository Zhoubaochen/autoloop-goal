"""外部事件入口（`POST /v1/events`）的准入：来源 IP 白名单、每分钟频控、投递台账。

推模式意味着这台机器要对外开一个口子，所以除了凭据之外再叠三层：

1. **来源 IP 白名单**（可选，`sources.http.allowIps`）：只认列出的地址 / 网段，
   空 = 不限制（本机回环场景够用）。反代后面时 remote 是 127.0.0.1，
   要么把反代地址放进来，要么在反代上加 IP 限制。
2. **每分钟上限**（`sources.http.ratePerMin`，默认 120，0 = 不限）：防脚本刷出成百上千个任务。
3. **投递台账**：最近 50 次谁投的、什么类型、接了几个规则、为什么被拒，
   页面「外部事件」那块直接看得到，出事时有据可查。
"""

from __future__ import annotations

import re

import ipaddress
import threading
import time
from collections import deque

from .textsafety import has_invisible

DEFAULT_RATE = 120          # 每分钟最多接多少次（0 = 不限）
AUDIT_KEEP = 50             # 台账留最近多少条


def parse_ips(raw) -> list[str]:
    """把页面/配置里的 IP 列表规整成字符串数组：换行或逗号分隔都认，去空去重。

    单个地址（`10.0.0.5`）、网段（`10.0.0.0/8`）都允许；写错的原样留着，
    等 `ip_allowed()` 判的时候按「匹配不上」处理（宁可多拒，不要放行错人）。
    """
    if not raw:
        return []
    if isinstance(raw, (list, tuple)):
        items = [str(x) for x in raw]
    else:
        items = str(raw).replace("\r", "\n").replace(",", "\n").split("\n")
    out: list[str] = []
    for it in items:
        v = str(it).strip()
        if v and v not in out:
            out.append(v)
    return out


def _norm_ip(ip: str) -> str:
    v = (ip or "").strip()
    if v.startswith("::ffff:"):        # IPv4 映射到 IPv6 的写法：127.0.0.1 会变成 ::ffff:127.0.0.1
        v = v[7:]
    return v


def ip_allowed(ip: str, patterns) -> bool:
    """这个来源在不在白名单里。白名单为空 = 不限制（返回 True）。"""
    pats = parse_ips(patterns)
    if not pats:
        return True
    ip = _norm_ip(ip)
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for p in pats:
        try:
            if "/" in p:
                if addr in ipaddress.ip_network(p, strict=False):
                    return True
            elif addr == ipaddress.ip_address(_norm_ip(p)):
                return True
        except ValueError:
            continue
    return False


class RateGuard:
    """每分钟最多 N 次（滑动窗口按来源 IP 各算各的）。0 = 不限。"""

    def __init__(self, limit: int = DEFAULT_RATE, window: float = 60.0):
        self.limit = max(0, int(limit or 0))
        self.window = float(window)
        self._hits: dict[str, deque] = {}
        self._lock = threading.Lock()

    def set_limit(self, limit: int):
        # 改上限时把窗口清空：否则把 120 调成 1 之后，之前攒的计数会立刻把新请求拒掉
        with self._lock:
            self.limit = max(0, int(limit or 0))
            self._hits.clear()

    def allow(self, ip: str) -> bool:
        if self.limit <= 0:
            return True
        now = time.time()
        with self._lock:
            q = self._hits.setdefault(_norm_ip(ip), deque())
            while q and now - q[0] > self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True


class Audit:
    """最近投递的台账（内存环形，重启清空——它不是业务事实，事实在 events 里）。"""

    def __init__(self, keep: int = AUDIT_KEEP):
        self._items: deque = deque(maxlen=max(1, keep))
        self._lock = threading.Lock()

    def add(self, **record):
        record.setdefault("ts", time.strftime("%Y-%m-%d %H:%M:%S"))
        with self._lock:
            self._items.append(record)

    def tail(self, n: int = 20) -> list[dict]:
        with self._lock:
            return list(self._items)[-n:][::-1]


# ---------------- 事件字段校验（type / object） ----------------
# 这两个值会被替换进提示词，来自外部，必须在入口就挡住换行、控制字符和协议围栏，
# 否则一条事件就能在提示词里"另起一行"写成新指令。
FIELD_LIMITS = {"type": 80, "object": 200}
_FIELD_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
FENCE_MARK = "```agent-autoloop"


def check_event_fields(etype, obj) -> str:
    """返回拒绝原因；空串表示通过。"""
    etype = str(etype or "")
    obj = str(obj or "")
    if not etype.strip():
        return "缺少事件类型 type"
    if len(etype) > FIELD_LIMITS["type"]:
        return f"事件类型过长（最多 {FIELD_LIMITS['type']} 个字符）"
    if len(obj) > FIELD_LIMITS["object"]:
        return f"处理对象过长（最多 {FIELD_LIMITS['object']} 个字符）"
    for name, val in (("事件类型", etype), ("处理对象", obj)):
        if _FIELD_CTRL.search(val):
            return f"{name}里不能有换行或控制字符"
        if has_invisible(val):
            return f"{name}里不能有零宽/双向控制字符"
        if FENCE_MARK in val:
            return f"{name}里不能包含 agent-autoloop 协议块"
    return ""
