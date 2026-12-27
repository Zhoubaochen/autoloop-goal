"""全局搜索：一句话，跨会话 / 工单 / 目标 / 自动化 / 交付物一起找。

为什么单独一层，而不是把会话那条 LIKE 放开到五个库：五种东西各有各的库、各有各的
主键，散在五个接口里让人先选"我要找哪种"——可人自己也不知道那句话记在会话里还是
写进工单了。所以统一入口只回答两件事：命中在哪、点开去哪。

命中片段（snippet）是这里最要紧的产出：只给标题和命中数，人还得一个个点进去才知道
为什么它被搜出来。片段一律带前后文，且不在这里做高亮——高亮是显示层的事，前端按
同一个词再包一次标记，后端给的是纯文本。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from autoloop.config import home_dir

# 一次搜索每类最多给几条：搜索是"找那个东西"，不是"列全库"。
PER_KIND = 6
# 片段里给命中词两侧各留多少字：太短看不出上下文，太长一屏放不下两行。
PAD = 46

SCOPES = ("chat", "ticket", "goal", "rule", "artifact")

LIKE_ESC = {"\\": "\\\\", "%": "\\%", "_": "\\_"}


def _norm(q: str) -> str:
    return " ".join(str(q or "").split())


def _like(q: str) -> str:
    return "%" + "".join(LIKE_ESC.get(ch, ch) for ch in q) + "%"


def snippet(text: str, q: str, pad: int = PAD) -> str:
    """命中词前后各截一段，两头用省略号标出被切掉了。

    找不到命中就退回开头那段：调用方已经确认过这条是命中的（可能命中的是标题），
    这时候给开头几句比给空字符串有用。
    """
    one = " ".join(str(text or "").split())
    if not one:
        return ""
    low = one.lower()
    at = low.find(q.lower()) if q else -1
    if at < 0:
        return one[: pad * 2] + ("…" if len(one) > pad * 2 else "")
    start = max(0, at - pad)
    end = min(len(one), at + len(q) + pad)
    head = "…" if start > 0 else ""
    tail = "…" if end < len(one) else ""
    return head + one[start:end] + tail


def _stamp(ts: str) -> str:
    return str(ts or "").replace("T", " ")[:16]


# ---------------- 会话 ----------------
def _chats(chats, q: str, limit: int) -> list[dict]:
    rows = chats.list(q=q, limit=limit * 3) or []
    out: list[dict] = []
    for row in rows:
        cid = str(row.get("id") or "")
        title = str(row.get("title") or "")
        title_hit = q.lower() in title.lower()
        # 标题命中也顺手找一句正文：只说「标题里有这个词」的话，人还是不知道那段里
        # 到底说了什么；有正文命中就把它摆出来，没有就只显示标题命中。
        msg = chats.match_message(cid, q)
        out.append({
            "kind": "chat",
            "id": cid,
            "title": title or "未命名会话",
            "sub": snippet(str((msg or {}).get("content") or ""), q) if msg else "",
            "hitIn": "title" if title_hit else "body",
            "by": str((msg or {}).get("by") or ""),
            "when": _stamp(row.get("updated") or ""),
            "msgId": int((msg or {}).get("id") or 0),
            "link": "",
        })
        if len(out) >= limit:
            break
    return out


# ---------------- 工单 ----------------
def _tickets(svc, q: str, limit: int) -> list[dict]:
    store = svc.store
    out: list[dict] = []
    for project in svc.list_projects():
        pid = str(project.get("id") or "")
        for ticket in store.list_tickets(pid):
            hay = " ".join([str(ticket.get("id") or ""), str(ticket.get("title") or ""),
                            str(ticket.get("brief") or "")])
            if q.lower() not in hay.lower():
                continue
            out.append({
                "kind": "ticket",
                "id": str(ticket.get("id") or ""),
                "title": str(ticket.get("title") or ticket.get("id") or ""),
                "sub": snippet(str(ticket.get("brief") or ""), q),
                "meta": f"{project.get('name') or pid} · {ticket.get('status') or ''}",
                "when": _stamp(ticket.get("updated_at") or ticket.get("created_at") or ""),
                "link": f"/factory#/p/{pid}/t/{ticket.get('id')}",
            })
            if len(out) >= limit:
                return out
    return out


# ---------------- 目标 ----------------
def _goals(q: str, limit: int) -> list[dict]:
    root = home_dir() / "goal_v3"
    if not root.is_dir():
        return []
    out: list[dict] = []
    for path in sorted(root.glob("*/goal.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            goal = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(goal, dict):
            continue
        title = str(goal.get("title") or "")
        outcome = str(goal.get("outcome") or "")
        if q.lower() not in (title + " " + outcome).lower():
            continue
        out.append({
            "kind": "goal",
            "id": str(goal.get("id") or path.parent.name),
            "title": title or path.parent.name,
            "sub": snippet(outcome, q),
            "meta": str(goal.get("status") or ""),
            "when": _stamp(goal.get("updated_at") or goal.get("created_at") or ""),
            "link": "/v3/?goal=" + str(goal.get("id") or path.parent.name),
        })
        if len(out) >= limit:
            break
    return out


# ---------------- 自动化任务 ----------------
def _rules(q: str, limit: int) -> list[dict]:
    path = home_dir() / "rules.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rules = data.get("rules") if isinstance(data, dict) else None
    out: list[dict] = []
    for rule in (rules or []):
        if not isinstance(rule, dict):
            continue
        name = str(rule.get("name") or "")
        prompt = str(rule.get("prompt") or "")
        when = rule.get("when")
        when_text = json.dumps(when, ensure_ascii=False) if isinstance(when, dict) else str(when or "")
        if q.lower() not in (name + " " + prompt + " " + when_text).lower():
            continue
        out.append({
            "kind": "rule",
            "id": name,
            "title": name or "(未命名规则)",
            "sub": snippet(prompt or when_text, q),
            "meta": ("已启用" if rule.get("enabled", True) else "已停用"),
            "when": _stamp(rule.get("updated_at") or rule.get("created_at") or ""),
            "link": "/factory?panel=rules",
        })
        if len(out) >= limit:
            break
    return out


# ---------------- 交付物 ----------------
def _artifacts(svc, q: str, limit: int) -> list[dict]:
    from . import artifacts as art

    out: list[dict] = []
    for project in svc.list_projects():
        pid = str(project.get("id") or "")
        for item in art.listing(pid, limit=80):
            hay = f"{item.get('name') or ''} {item.get('title') or ''}"
            if q.lower() not in hay.lower():
                continue
            out.append({
                "kind": "artifact",
                "id": str(item.get("name") or ""),
                "title": str(item.get("title") or item.get("name") or ""),
                "sub": str(item.get("name") or ""),
                "meta": f"{project.get('name') or pid} · {item.get('kind') or ''}",
                "when": str(item.get("mtime") or ""),
                "link": str(item.get("url") or ""),
            })
            if len(out) >= limit:
                return out
    return out


def run(svc, chats, q: str, scope: str = "", limit: int = PER_KIND) -> dict:
    """按范围跑一遍。scope 空＝全找；只认那五个词，别的一律当全找。"""
    word = _norm(q)
    if not word:
        return {"q": "", "scope": "", "groups": [], "total": 0}
    scope = str(scope or "").strip()
    if scope not in SCOPES:
        scope = ""
    want = (scope,) if scope else SCOPES
    groups: list[dict] = []
    for kind in want:
        try:
            if kind == "chat":
                items = _chats(chats, word, limit)
            elif kind == "ticket":
                items = _tickets(svc, word, limit)
            elif kind == "goal":
                items = _goals(word, limit)
            elif kind == "rule":
                items = _rules(word, limit)
            else:
                items = _artifacts(svc, word, limit)
        except Exception:  # noqa: BLE001
            # 一个源坏了不该把整次搜索搞挂：别的种类的命中照样有用
            items = []
        if items:
            groups.append({"kind": kind, "items": items})
    return {"q": word, "scope": scope, "groups": groups,
            "total": sum(len(g["items"]) for g in groups)}
