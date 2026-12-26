"""把自动化任务（规则）的节点写进会话。

为什么要有这一层：任务是后台跑的，跑完/等拍板只弹一条桌面通知，
人离开电脑就错过了；而且团队共用一条会话时，别人根本不知道
「有东西跑完了」「有事等他拍板」。规则上配一个 notifyChat 之后，
这些节点就变成会话里的一条消息，同会话的人打开就能看到、当场拍板。

落点刻意是「一条普通 bot 消息 + 结构化 meta」，不是新表：
- 会话历史本来就会被注入下一轮上下文，Agent 也能看到「这条任务跑完了」；
- 消息 meta 里带 kind/rule/job/card/options，前端据此渲染成卡片和按钮
  （见 chat.html 的 drawAutoCard），刷新后仍然是同一张卡，不重算。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from ..config import home_dir, load_rules
from ..log import exc

# notice.kind -> 会话里那张卡的 kind
_KIND = {"ask": "ask", "result": "done", "notice": "done", "fail": "fail",
         "skipped": "skip"}

_stores: dict[str, object] = {}

# 「草案 id：dff772473edae」这类自述——用来对账 agent 说的和目录里真有的
_CLAIM_DRAFT_RE = re.compile(r"草案[^\n。；，]{0,24}?([0-9a-f]{12,16})")


def _store(home: Path):
    """ChatStore 按库路径缓存：通知来得不频繁，但也没必要每条都重开连接。"""
    key = str(home / "chat.sqlite3")
    if key not in _stores:
        from .chats import ChatStore
        _stores[key] = ChatStore(key)
    return _stores[key]


def _find_rule(home: Path, name: str):
    if not name:
        return None
    try:
        for r in load_rules(home / "rules.json"):
            if r.name == name:
                return r
    except Exception:
        # 规则文件坏了不该让通知链断掉：记一笔，按「没配通知」处理
        exc("automation_chat", "读规则失败（这条通知没进会话）", rule=name)
    return None


def _compose(kind: str, rule_name: str, notice: dict) -> tuple[str, dict]:
    card = notice.get("card") or {}
    text = str(notice.get("text") or "").strip()
    if kind == "ask":
        title = str(card.get("title") or "需要你拍板")
        body = str(card.get("text") or "").strip()
        options = [str(o) for o in (card.get("options") or [])]
        lines = [f"【自动化任务】「{rule_name}」等你拍板：{title}"]
        if body:
            lines.append(body)
        if options:
            lines.append("可选项：" + " / ".join(options))
        content = "\n".join(lines)
        meta = {"kind": "ask", "status": "open", "title": title, "text": body,
                "options": options, "card": card.get("id") or "", "key": card.get("key") or ""}
    elif kind == "fail":
        content = f"【自动化任务】「{rule_name}」执行失败\n{text or '没有留下错误信息'}"
        meta = {"kind": "fail", "status": "failed", "title": "执行失败", "text": text}
    elif kind == "skip":
        # 「什么都没发生」才是人最容易漏掉的情况：宁可留一行也不要不吭声。
        # n 是同一规则连续被挡的次数（内核进程内计数），连续同类合并显示。
        n = int(notice.get("n") or 1)
        why = text or "条件不满足"
        # 内核写的原因句自带「规则名」，卡片上已经有规则名了，再排一遍是重复
        prefix = f"「{rule_name}」"
        if why.startswith(prefix):
            why = why[len(prefix):].lstrip("，, ")
        head = (f"【自动化任务】「{rule_name}」最近 {n} 条事件都没处理"
                if n > 1 else f"【自动化任务】「{rule_name}」这次没处理")
        content = f"{head}\n{why}"
        meta = {"kind": "skip", "status": "skipped",
                "text": why, "n": n, "at": round(time.time(), 3)}
    else:
        body = text or "跑完了，没有额外说明。"
        content = f"【自动化任务】「{rule_name}」已跑完\n{body}"
        meta = {"kind": "done", "status": "done", "title": "已跑完", "text": text}
    meta.update({"rule": rule_name, "job": notice.get("job") or ""})
    return content, meta


def _draft_note(home: Path, job: str, text: str = "") -> tuple[int, str]:
    """这一轮到底写没写东西——按草案算，不听 agent 自己嘴上说的。"""
    job = str(job or "").strip()
    if not job:
        return 0, ""
    try:
        from .matters import list_drafts
        n = len(list_drafts(home=home, job=job, limit=0))
    except Exception:
        return 0, ""
    if n:
        return n, f"这一轮写了 {n} 条草案，等你批准。"
    # 嘴上说建了、目录里没有：这种「说了没做」比不做更危险，得点名。
    claim = _CLAIM_DRAFT_RE.search(str(text or ""))
    if claim:
        return 0, (f"它说建了草案 {claim.group(1)}，但草案目录里查不到这一条——"
                   "要么压根没建，要么已经批过。这轮实际上没写进表。")
    return 0, ("这一轮没有写进任何草案——它判断不用动手。"
               "如果它判断错了，说明规则的条件或提示词要给得更明确。")


def _targets(store, rule, owner: str) -> list[tuple[str, str]]:
    """这条规则这次该写进哪些会话：[(chat_id, via)]。

    via=owner 是规则自己挂的归属会话（一个），via=sub 是别的会话主动订阅。
    同一个会话既是归属又订阅了，只写一条（按 owner 算）。
    """
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    owner = str(owner or "").strip()
    if owner:
        out.append((owner, "owner"))
        seen.add(owner)
    try:
        subs = store.subscribers(rule.name) or []
    except Exception:
        subs = []
    for cid in subs:
        cid = str(cid or "").strip()
        if cid and cid not in seen:
            out.append((cid, "sub"))
            seen.add(cid)
    return out


_SKIP_MERGE_WINDOW = 1800.0     # 半小时内同规则的连续「没处理」合并成一条


def _prev_skip(store, cid: str, rule_name: str) -> dict | None:
    """找最近一条同规则的「没处理」消息，用于把连续跳过合并成一行。"""
    try:
        recent = store.messages(cid, limit=20)
    except Exception:
        return None
    now = time.time()
    for m in reversed(recent):
        try:
            auto = (json.loads(m.get("meta") or "{}") or {}).get("automation") or {}
        except (ValueError, TypeError):
            continue
        if auto.get("kind") != "skip" or str(auto.get("rule") or "") != rule_name:
            continue
        try:
            at = float(auto.get("at") or 0)
        except (TypeError, ValueError):
            at = 0.0
        # 只看最近那一条同规则跳过：已经过窗就不再往上翻，直接新开一行。
        return m if (at and now - at <= _SKIP_MERGE_WINDOW) else None
    return None


def on_notice(notice: dict, home: Path | None = None) -> dict:
    """一条 notice 进来，写进归属会话和所有订阅了这条规则的会话。
    返回 {"ok":bool, "reason":..., "chats":[...], "skipped":[...], "mids":{...}}，
    不抛异常——通知发不出去绝不能影响任务本身（调用方在 Notifier.send 里）。
    一个目标写失败不影响其他目标。
    """
    notice = notice or {}
    kind = _KIND.get(str(notice.get("kind") or ""))
    if not kind:
        return {"ok": False, "reason": "kind-not-routed"}
    rule_name = str(notice.get("rule") or "").strip()
    if not rule_name:
        return {"ok": False, "reason": "no-rule"}
    home = Path(home) if home else home_dir()
    rule = _find_rule(home, rule_name)
    if rule is None:
        return {"ok": False, "reason": "rule-gone"}
    allowed = [k for k in str(getattr(rule, "notify_on", "") or "").split(",") if k]
    if kind not in allowed:
        return {"ok": False, "reason": "kind-off", "chat": str(getattr(rule, "notify_chat", "") or "")}

    store = _store(home)
    targets = _targets(store, rule, str(getattr(rule, "notify_chat", "") or ""))
    if not targets:
        return {"ok": False, "reason": "no-chat"}

    content, base = _compose(kind, rule_name, notice)
    if kind == "done":
        n, tip = _draft_note(home, str(notice.get("job") or ""),
                             notice.get("text") or "")
        if tip:
            content = f"{content}\n{tip}"
        base["drafts"] = n
    done: list[str] = []
    skipped: list[dict] = []
    mids: dict[str, object] = {}
    for cid, via in targets:
        try:
            if not store.exists(cid):
                skipped.append({"chat": cid, "via": via, "reason": "chat-gone"})
                continue
            meta = dict(base)
            meta["via"] = via
            if kind == "skip":
                # 连续被挡不该把会话刷成一片「没处理」：改上一条，只更新次数与最新原因。
                prev = _prev_skip(store, cid, rule_name)
                if prev is not None:
                    store.update_message(cid, int(prev["id"]), content)
                    done.append(cid)
                    mids[cid] = prev["id"]
                    continue
            msg = store.append(cid, "bot", content, store.dumps_meta({"automation": meta}))
            done.append(cid)
            mids[cid] = (msg or {}).get("id")
        except Exception as e:
            skipped.append({"chat": cid, "via": via, "reason": f"write-failed:{e}"})
            exc("automation_chat", "写会话失败（这条通知没进这段会话）",
                rule=rule_name, chat=cid, via=via, error=str(e))
    if not done:
        return {"ok": False, "reason": "all-skipped", "skipped": skipped}
    return {"ok": True, "chats": done, "skipped": skipped, "mids": mids}
