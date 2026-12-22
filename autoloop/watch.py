"""拍板事件流：谁关注哪个自动化任务，就只把那个任务的拍板推送给他。

为什么放在进程内而不是上 broker：hub 是一个进程，worker 是它的后台线程，
webapp 也在里面。一条内存总线就够，为一个通知引消息队列不值得。

订阅按「任务名」，不是按「全场」：一张拍板卡片必然来自某次任务运行，
notice 里带着 job.rule，所以拿规则名过滤就是准的。订阅为空 = 全都关注。
"""

from __future__ import annotations

import json
import queue
import threading
import time

MAX_PENDING = 64          # 单个连接最多积压多少条，超了丢最旧的
HEARTBEAT = 20.0          # 心跳间隔（秒）：客户端靠它判断连接是不是还活着
RETRY_MS = 3000           # 断线后客户端多久重连


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


class Subscriber:
    """一个 SSE 连接：只读，不能往回写任何东西。"""

    def __init__(self, rules=None):
        self.rules = {str(r).strip() for r in (rules or []) if str(r).strip()}
        self.q: queue.Queue = queue.Queue(maxsize=MAX_PENDING)
        self.seq = 0
        self.dropped = 0
        self.at = time.time()

    def wants(self, rule: str) -> bool:
        return not self.rules or str(rule or "") in self.rules


_lock = threading.Lock()
_subs: dict[int, Subscriber] = {}
_next_id = 0


def subscribe(rules=None) -> tuple[int, Subscriber]:
    global _next_id
    sub = Subscriber(rules)
    with _lock:
        _next_id += 1
        sid = _next_id
        _subs[sid] = sub
    return sid, sub


def unsubscribe(sid: int) -> None:
    with _lock:
        _subs.pop(sid, None)


def subscribers() -> int:
    with _lock:
        return len(_subs)


def publish(event: dict) -> int:
    """把一条事件发给所有关注它的订阅者，返回发出去了几份。"""
    if not isinstance(event, dict):
        return 0
    rule = str(event.get("rule") or "")
    with _lock:
        targets = [s for s in _subs.values() if s.wants(rule)]
    for sub in targets:
        sub.seq += 1
        item = dict(event)
        item["seq"] = sub.seq
        try:
            sub.q.put_nowait(item)
        except queue.Full:
            # 没人读的时候不要无限长：丢最旧的，记一笔，让人知道漏过
            sub.dropped += 1
            try:
                sub.q.get_nowait()
                sub.q.put_nowait(item)
            except (queue.Empty, queue.Full):
                pass
    return len(targets)


def event_from_notice(notice: dict) -> dict | None:
    """内核的 notice → 事件流里的样子。只管拍板，结果通知不进来。"""
    if not isinstance(notice, dict):
        return None
    kind = str(notice.get("kind") or "")
    rule = str(notice.get("rule") or "")
    if kind == "ask":
        card = notice.get("card") or {}
        return {
            "type": "ask",
            "rule": rule,
            "job": str(notice.get("job") or ""),
            "card": str(card.get("id") or ""),
            "title": str(card.get("title") or ""),
            "text": str(card.get("text") or ""),
            "options": [str(o) for o in (card.get("options") or [])],
            "at": _now(),
        }
    if kind == "answer":
        return {
            "type": "answer",
            "rule": rule,
            "job": str(notice.get("job") or ""),
            "text": str(notice.get("text") or ""),
            "at": _now(),
        }
    return None


def publish_notice(notice: dict) -> int:
    """通知通道收到什么，这里就跟着推一份（只挑拍板那两类）。"""
    ev = event_from_notice(notice)
    return publish(ev) if ev else 0


def frames(sub: Subscriber, heartbeat: float = HEARTBEAT):
    """SSE 帧：先给 retry，再按心跳保活，有事件就发。"""
    yield "retry: %d\n\n" % RETRY_MS
    yield ": hello\n\n"
    last = time.time()
    while True:
        try:
            item = sub.q.get(timeout=1.0)
        except queue.Empty:
            if time.time() - last >= heartbeat:
                last = time.time()
                yield ": ping\n\n"
            continue
        last = time.time()
        yield "id: %d\ndata: %s\n\n" % (item.get("seq") or 0,
                                        json.dumps(item, ensure_ascii=False))
        if sub.dropped:
            # 漏过事件要说出来，否则人以为自己没错过
            yield "data: %s\n\n" % json.dumps(
                {"type": "gap", "dropped": sub.dropped}, ensure_ascii=False)
            sub.dropped = 0


def _when_text(when) -> str:
    """触发方式说成人话；认不出来就原样带出来，不猜。

    when 在真实环境里是 config.When 这个 dataclass（不是 dict），
    所以两种都要认：dict 走 get，对象走 getattr。
    """
    def pick(key, default=None):
        if isinstance(when, dict):
            return when.get(key, default)
        return getattr(when, key, default)

    if when is None:
        return ""
    parts = []
    cron = pick("cron")
    if cron:
        parts.append("定时 %s" % cron)
    if pick("dirs"):
        parts.append("文件变化")
    if pick("sources") or pick("types") or pick("objects"):
        parts.append("外部事件")
    if pick("manual"):
        parts.append("可手动")
    if parts:
        return "、".join(parts)
    if isinstance(when, dict):
        return "、".join(str(k) for k in when) if when else ""
    if hasattr(when, "cron"):        # 是 When 但什么都没配（纯手动任务）
        return ""
    return str(when)                 # 认不出的类型原样带出来，别装作知道


def list_rules(kernel) -> list[dict]:
    """给人选的自动化任务清单：名字、是否启用、怎么触发。"""
    out = []
    for name, rule in sorted(getattr(kernel, "rules", {}).items()):
        try:
            when = getattr(rule, "when", None)
            out.append({
                "name": str(name),
                "enabled": bool(getattr(rule, "enabled", True)),
                "when": _when_text(when),
                "agent": str(getattr(rule, "agent", "") or ""),
            })
        except Exception:                    # 单个规则读不出来不该毁掉整张清单
            out.append({"name": str(name), "enabled": True, "when": "", "agent": ""})
    return out
