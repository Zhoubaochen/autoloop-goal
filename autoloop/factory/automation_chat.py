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

from pathlib import Path

from ..config import home_dir, load_rules
from ..log import exc

# notice.kind -> 会话里那张卡的 kind
_KIND = {"ask": "ask", "result": "done", "notice": "done", "fail": "fail"}

_stores: dict[str, object] = {}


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
    else:
        body = text or "跑完了，没有额外说明。"
        content = f"【自动化任务】「{rule_name}」已跑完\n{body}"
        meta = {"kind": "done", "status": "done", "title": "已跑完", "text": text}
    meta.update({"rule": rule_name, "job": notice.get("job") or ""})
    return content, meta


def on_notice(notice: dict, home: Path | None = None) -> dict:
    """一条 notice 进来，配了通知会话就往那条会话里写一条消息。

    返回 {"ok":bool, "reason":..., "chat":..., "mid":...}，不抛异常——
    通知发不出去绝不能影响任务本身（调用方在 Notifier.send 里）。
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
    cid = str(getattr(rule, "notify_chat", "") or "").strip()
    if not cid:
        return {"ok": False, "reason": "no-chat"}
    allowed = [k for k in str(getattr(rule, "notify_on", "") or "").split(",") if k]
    if kind not in allowed:
        return {"ok": False, "reason": "kind-off", "chat": cid}

    store = _store(home)
    try:
        if not store.exists(cid):
            return {"ok": False, "reason": "chat-gone", "chat": cid}
        content, meta = _compose(kind, rule_name, notice)
        msg = store.append(cid, "bot", content, store.dumps_meta({"automation": meta}))
        return {"ok": True, "chat": cid, "mid": (msg or {}).get("id")}
    except Exception as e:
        exc("automation_chat", "写会话失败（这条通知没进会话）",
            rule=rule_name, chat=cid, error=str(e))
        return {"ok": False, "reason": f"write-failed:{e}", "chat": cid}
