"""正在跑的那一轮：谁在问、问到哪了、已经吐了多少字。

为什么要在服务端记这个：页面切走再回来，浏览器那一侧的 fetch 流和 DOM 都没了，
但 Agent 还在后台跑。没有这块状态，回来就只能看到一个「空」的会话，等人以为
活儿丢了、再问一遍——那才是真的丢。

所以每轮在被接单时就登记一条：
  cid -> {turn, by, ip, started, stage, text, status}
页面回来先查这里，有在跑的就把已生成的字先画出来，再接着轮询直到落库。

内存里就够：hub 是单进程，worker 是它的线程；服务重启本来就没人跑了。
"""
from __future__ import annotations

import threading
import time

# 超过这个时间还没结束，就当它已经死了（Agent 卡住不该永远占着"正在回答"）
STALE = 45 * 60

_lock = threading.Lock()
_live: dict[str, dict] = {}


def _now() -> float:
    return time.time()


def start(cid: str, turn: str = "", by: str = "", ip: str = "", agent: str = "") -> None:
    if not cid:
        return
    with _lock:
        _sweep()
        _live[str(cid)] = {"turn": str(turn or ""), "by": str(by or ""),
                           "ip": str(ip or ""), "agent": str(agent or ""),
                           "started": _now(), "stage": "", "text": "",
                           "status": "running"}


def stage(cid: str, text: str) -> None:
    """当前在干什么（「正在读工单」「正在跑命令」），给人一个进度感。"""
    with _lock:
        rec = _live.get(str(cid or ""))
        if rec and rec["status"] == "running":
            rec["stage"] = str(text or "")[:200]


def append(cid: str, text: str) -> None:
    """把已经生成的字追加进去：页面回来时能直接把这段先画上。"""
    with _lock:
        rec = _live.get(str(cid or ""))
        if rec and rec["status"] == "running":
            rec["text"] = (rec["text"] + str(text or ""))[-20000:]


def finish(cid: str) -> None:
    """这一轮结束了（成功/报错/被终止都算）：状态清掉，正文已经在库里。"""
    with _lock:
        _live.pop(str(cid or ""), None)


def get(cid: str) -> dict | None:
    with _lock:
        _sweep()
        rec = _live.get(str(cid or ""))
        if not rec:
            return None
        out = dict(rec)
    out["elapsed"] = round(_now() - float(out.get("started") or _now()), 1)
    out.pop("started", None)
    return out


def busy(cid: str) -> bool:
    rec = get(cid)
    return bool(rec and rec.get("status") == "running")


def _sweep() -> None:
    now = _now()
    dead = [k for k, v in _live.items() if now - float(v.get("started") or 0) > STALE]
    for k in dead:
        _live.pop(k, None)
