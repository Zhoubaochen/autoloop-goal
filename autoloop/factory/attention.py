"""项目「待你处理」（attention）：判据、指纹、账本。

只回答两件事：

1. 这个项目现在有哪些工单在等人动手（``scan``）；
2. 同一件事以前推过没有（``pending`` + 账本）。

为什么按状态扫，而不是在状态转移处挂钩子：钩子只覆盖「这一轮跑完」这一个时刻，
人手动点暂停产生的 ``held``、服务重启后遗留的 ``ready_to_merge``、跨进程改状态的
工单都不会经过钩子。扫状态是唯一不漏的口径，代价是同一件事会被反复扫到，所以
必须有指纹挡重复。

指纹的构成刻意包含「进展」而不是只有状态：``blocked`` 换了失败原因、``changes_requested``
进到下一轮，这些都该重新提醒一次；状态没变、轮次没变、原因没变，就认为「已经告诉过人了」。
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

# 状态 -> (短语, 一句解释)。只有这些状态算「在等人」：
# queued / implementing / ci_running / reviewing 是机器在跑，merged 是结束了。
WAITING = {
    "ready_to_merge": ("门禁全绿", "等你合并"),
    "awaiting_gate": ("等人拍板", "清单在手，等你看过点继续"),
    "changes_requested": ("没过", "要你决定改口径还是再跑一轮"),
    "blocked": ("卡住了", "跑挂了，要你处理"),
    "held": ("已暂停", "你按了暂停，等你点继续"),
}

# 出手顺序：越靠前越该先看。合并和卡死最急，暂停最不急。
ORDER = ["blocked", "ready_to_merge", "awaiting_gate", "changes_requested", "held"]

LEDGER = ".attention.json"


def _ledger_path(store, pid: str) -> Path:
    return store.project_dir(pid) / LEDGER


def load_ledger(store, pid: str) -> dict:
    path = _ledger_path(store, pid)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"pushed": {}}
    if not isinstance(data, dict):
        return {"pushed": {}}
    pushed = data.get("pushed")
    if not isinstance(pushed, dict):
        pushed = {}
    return {"pushed": pushed}


def save_ledger(store, pid: str, ledger: dict) -> None:
    path = _ledger_path(store, pid)
    try:
        path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        # 账本写不进去只意味着可能重复提醒一次，不该把推送本身搞失败
        pass


def fingerprint(item: dict) -> str:
    """一条待处理项的身份：工单 + 状态 + 段 + 轮次 + 原因摘要。

    带轮次是为了「再跑一轮又挂了」能重新提醒；带原因摘要是因为同一个 blocked
    换了失败原因属于新信息，不该被旧账本吞掉。
    """
    raw = "|".join([
        str(item.get("ticket") or ""),
        str(item.get("status") or ""),
        str(item.get("stage") or ""),
        str(item.get("attempt") or ""),
        str(item.get("reason") or "")[:80],
    ])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def scan(store, pid: str) -> list[dict]:
    """扫这个项目下所有在等人的工单，按急迫程度排序。"""
    items: list[dict] = []
    for ticket in store.list_tickets(pid):
        status = str(ticket.get("status") or "")
        if status not in WAITING:
            continue
        phrase, hint = WAITING[status]
        attempts = ticket.get("attempts") or []
        reason = ""
        if status == "blocked":
            reason = str(ticket.get("blocked") or "").strip()
        elif status == "changes_requested":
            reason = str(ticket.get("blocked") or "").strip()
        gate = ticket.get("gate") or {}
        item = {
            "ticket": str(ticket.get("id") or ""),
            "title": str(ticket.get("title") or ""),
            "status": status,
            "statusText": phrase,
            "hint": hint,
            "stage": str(ticket.get("stage") or ""),
            "attempt": len(attempts) if isinstance(attempts, list) else 0,
            "gateStage": str(gate.get("stage") or ""),
            "reason": reason[:300],
            "updatedAt": str(ticket.get("updated_at") or ""),
        }
        item["fingerprint"] = fingerprint(item)
        items.append(item)
    items.sort(key=lambda x: (ORDER.index(x["status"]), x.get("updatedAt") or ""))
    return items


def pending(store, pid: str) -> tuple[list[dict], list[dict]]:
    """返回 (还没推过的, 全部)。已经推过的不再重复打扰人。"""
    ledger = load_ledger(store, pid)
    pushed = ledger.get("pushed") or {}
    all_items = scan(store, pid)
    fresh = [it for it in all_items if it["fingerprint"] not in pushed]
    return fresh, all_items


def mark_pushed(store, pid: str, items: list[dict]) -> None:
    """记账：把这次推出去的指纹记下来，并顺手清掉已经不再等待的旧指纹。"""
    ledger = load_ledger(store, pid)
    pushed = ledger.get("pushed") or {}
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    alive = {it["fingerprint"] for it in scan(store, pid)}
    # 只留还在等待的指纹：工单已经合并/重跑过了，旧指纹没有留着的价值
    pushed = {k: v for k, v in pushed.items() if k in alive}
    for it in items:
        pushed[it["fingerprint"]] = now
    save_ledger(store, pid, {"pushed": pushed})


def render(project: dict, items: list[dict], total: int) -> str:
    """拼成一条能直接读的会话消息。第一行给结论，后面逐条列。"""
    name = str(project.get("name") or project.get("id") or "")
    lines = [f"**{name} · 待你处理 {len(items)} 件**"]
    for i, it in enumerate(items, 1):
        head = f"{i}. [{it['statusText']}] #{it['ticket']} {it['title']}"
        lines.append(head)
        detail = it.get("hint") or ""
        if it.get("reason"):
            detail = f"{detail}：{it['reason']}"
        if detail:
            lines.append(f"   {detail}")
    if len(items) < total:
        lines.append(f"（另有 {total - len(items)} 件此前已提醒过，处理完不会再出现在这里）")
    return "\n".join(lines)
