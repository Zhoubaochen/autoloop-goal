"""把会话里 `@会话:<id>` 指到的内容摆到 Agent 眼前。

为什么要有这一层：引用卡在前端只是「哪一段 + 多少条 + 一条链接」，那是给人看的。
Agent 那边如果也只收到一个 id，让它「总结一下这段」就只能靠编——它压根没读过。
所以发消息前把被引用会话的最近几条原文按人话摘录一段塞进现场，跟 @工单 / @项目
那种「对象就是来源」的思路一致，只是会话的来源就是它自己的正文。
"""
from __future__ import annotations

import re
from pathlib import Path

# 中文、英文两种 token 都认（界面语言切了就换写法），末尾的 id 只取字母数字
_CHAT_REF_RE = re.compile(r"@(?:会话|会话记录|chats?)\s*:\s*([0-9A-Za-z_-]{4,40})")

# 一条消息最多带这么多字：引用是为了「知道在讲什么」，不是为了搬全文。
MSG_CHARS = 600
# 一段会话最多几条、整体的字符预算（两段会话一起算）
MAX_MSGS = 12
MAX_CHATS = 2
BUDGET = 6000


def chat_ids_in(text: str) -> list[str]:
    """这句话 @ 到哪几段会话（去重、保序）。"""
    out: list[str] = []
    for m in _CHAT_REF_RE.finditer(str(text or "")):
        cid = m.group(1)
        if cid not in out:
            out.append(cid)
    return out


def _store():
    # 直接开一份连接：这段逻辑可能在请求线程之外的上下文里跑，不依赖 Flask 的 app。
    from autoloop.config import home_dir

    from .chats import ChatStore
    return ChatStore(Path(home_dir()) / "chat.sqlite3")


def _visible(store, cid: str, actor: str, actors=None) -> dict | None:
    """跟左栏列表同一个判据：@ 引用不能变成越权读别人的会话。

    名字要放宽成「这个人认过的名字」：署名会变（local → IP 昵称），
    只按当前名字找会让自己的旧会话既列不出也 @ 不到。
    """
    names = [str(x) for x in (actors or []) if str(x or "").strip()]
    if not names and str(actor or "").strip():
        names = [str(actor)]
    for row in store.list(actors=names, limit=500, archived=None) or []:
        if str(row.get("id") or "") == cid:
            return row
    return None


def _one_line(s: str, limit: int = 0) -> str:
    one = " ".join(str(s or "").split())
    if limit and len(one) > limit:
        one = one[:limit] + "…"
    return one


def context_lines(text: str, actor: str = "", limit_msgs: int = MAX_MSGS,
                  budget: int = BUDGET, actors=None) -> list[str]:
    """返回要拼进提示词的几行；没有会话引用就返回空列表。"""
    ids = chat_ids_in(text)[:MAX_CHATS]
    if not ids:
        return []
    try:
        store = _store()
    except Exception:  # noqa: BLE001 - 库打不开就当没有引用，别让这句话发不出去
        return []
    head = ["用户 @ 了这些会话。下面是那段会话的原文摘录（人说的话和 Agent 的回答都在）——"
            "要总结、追问、接着做，都按这里的实际内容答；没读到的东西不要编，"
            "也不要只看标题猜。"]
    lines: list[str] = []
    used = 0
    for cid in ids:
        row = _visible(store, cid, actor, actors=actors)
        if not row:
            lines.append(f"- @会话:{cid} 打不开（不是你名下的会话或已被删掉），"
                         "要引用它的内容就先跟用户确认。")
            continue
        title = _one_line(row.get("title") or cid, 40)
        lines.append("")
        lines.append(f"【会话 {cid} · {title} · 共 {int(row.get('count') or 0)} 条 · "
                     f"最近更新 {row.get('updated') or ''}】")
        try:
            msgs = store.messages(cid, limit=limit_msgs) or []
        except Exception:  # noqa: BLE001
            msgs = []
        for m in msgs[-limit_msgs:]:
            role = str(m.get("role") or "")
            who = "Agent" if role == "bot" else (str(m.get("by") or "").strip() or "用户")
            body = _one_line(m.get("content") or "")
            if len(body) > MSG_CHARS:
                body = body[:MSG_CHARS] + "…"
            if not body:
                continue
            if used + len(body) > budget:
                lines.append("（后面还有，按下限截断了；要看全的再引用一次并说明看哪几条）")
                break
            used += len(body)
            lines.append(f"- {who}：{body}")
    return head + lines
