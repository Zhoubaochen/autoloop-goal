"""一句话操作软件工厂。

不做「猜你要干嘛」的黑箱：先按动作用正则认出来，再解析参数（哪条工单、哪个项目、
改成什么），最后直接调 service 的既有接口。认不出来就老老实实说没听懂并给例子，
而不是含糊地回一句「已处理」。

动作一览（都是页面上真有的按钮，没有额外造能力）：
  status 查状态 / create 建工单 / run 跑一轮 / cancel 强制终止 / pause 暂停 / resume 恢复
  approve 通过 / reject 退回 / note 补需求 / rewind 打回前段 / merge 合并 / budget 改预算
  issues 拉取 issue / sync 同步 issue
"""
from __future__ import annotations

import re
from typing import Any

from .service import RUNNING_STATUS, STAGE_LABEL, FactoryError, FactoryService

# 认动作：先认动词，动作之间互不吞并（顺序就是优先级）
_ACTS = [
    # 先认可执行动词，再认查询：否则「把卡住的那单再跑一轮」会被「卡住」抢成查询
    ("cancel", r"强制终止|终止|停止|停掉|停下|别跑了|中断这轮|取消这轮|杀掉"),
    ("create", r"建个工单|建一?个?工单|新建工单|提个工单|提一?个?工单|登记工单|开个工单|做个需求|加个工单"),
    ("run", r"跑一轮|再跑|重跑|开工|跑起来|接着跑|继续跑|开始跑|跑一下"),
    ("merge", r"合并|合进|并入基线|merge"),
    ("approve", r"通过|批准|approve"),
    ("reject", r"退回|打回|重做|不通过|reject"),
    ("rewind", r"打回到|重新做需求|回到需求分析|回到方案设计"),
    ("note", r"补充需求|补个需求|加个需求|需求补充|补充点"),
    ("resume", r"恢复|继续自动|放开|不要暂停"),
    ("pause", r"暂停|挂起|先别往下"),
    ("budget", r"预算"),
    ("issues_pull", r"拉取\s*issue|拉issue|拉工单池|看看issue|列出issue"),
    ("issues_sync", r"同步.{0,20}issue|issue.{0,10}同步|刷新issue|同步工单池"),
    ("status", r"状态|进度|情况|哪些|有什么|在跑|卡住|阻塞|待复核|还有多少|概览|看看"),
]

_EXAMPLES = [
    "给导出功能建个工单，要求能选时间范围",
    "现在有哪些在跑、哪些卡住了",
    "把卡住的那单再跑一轮",
    "停掉正在跑的那单",
    "通过这单的需求分析，进方案设计",
    "把这单打回需求分析，理由：边界没写清",
    "项目预算改成10",
    "同步一下 gitee 上的 issue",
]


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def detect(text: str) -> str:
    """认动作。没认出来返回空串。"""
    t = _norm(text)
    for act, pat in _ACTS:
        if re.search(pat, t, re.I):
            return act
    return ""


def _stage_of(text: str) -> str:
    t = _norm(text)
    if re.search(r"需求分析|分析段|analysis", t, re.I):
        return "analysis"
    if re.search(r"方案设计|设计段|design", t, re.I):
        return "design"
    if re.search(r"开发|dev|实现", t, re.I):
        return "dev"
    if re.search(r"测试|test|验收", t, re.I):
        return "test"
    return ""


def _find_ticket(svc: FactoryService, pid: str, text: str) -> dict:
    """认哪条工单：显式 id > 标题片段 > 当前最该被操作的那条。"""
    project = svc.get_project(pid)
    tickets = project.get("tickets") or []
    if not tickets:
        return {}
    m = re.search(r"t_\d+", text)
    if m:
        for t in tickets:
            if t["id"] == m.group(0):
                return t
        raise FactoryError("ticket_missing", f"这个项目里没有 {m.group(0)}", "把标题里的一段写进来说哪单")
    # 标题片段：拿话里最长的中文/英文词组去匹配（去掉动词和虚词）
    words = [w for w in re.findall(r"[A-Za-z0-9_]+|\w{2,}", _norm(text))]
    for w in sorted(words, key=len, reverse=True):
        if len(w) < 2:
            continue
        for t in tickets:
            if w and w in str(t.get("title") or ""):
                return t
    # 没有指认：按话里的暗示挑最该动的状态，再退到「最近更新的」
    want = []
    if re.search(r"卡住|阻塞|失败|没通过|待改", text):
        want = ["blocked", "changes_requested"]
    elif re.search(r"待复核|复核|等我看", text):
        want = ["awaiting_gate"]
    elif re.search(r"可合并|合并", text):
        want = ["ready_to_merge"]
    for status in (want or []) + list(RUNNING_STATUS) + ["awaiting_gate", "ready_to_merge", "blocked"]:
        for t in tickets:
            if t.get("status") == status:
                return t
    return tickets[-1]


_PID_RE = re.compile(r"[\w\-]{2,}")


def _find_project(svc: FactoryService, pid: str, text: str) -> str:
    projects = svc.list_projects()
    if pid and any(p["id"] == pid for p in projects):
        return pid
    if len(projects) == 1:
        return projects[0]["id"]
    for p in projects:
        if p["id"] in text or str(p.get("name") or "") in text:
            return p["id"]
    if not projects:
        raise FactoryError("project_missing", "一个项目都没有", "先在首页新建一个项目")
    raise FactoryError("project_ambiguous", "没说是哪个项目",
                       "带上项目名或 id 再说一遍，比如「autoloop-ui 预算改成10」")


def _title_and_brief(text: str) -> tuple[str, str, list[str]]:
    """从一句话里拆出标题 / 说明 / 验收。"""
    t = _norm(text)
    t = re.sub(r"^(帮我|请|麻烦)?(给|在)?", "", t)
    t = re.sub(r"(建个工单|建一个?工单|新建工单|提个工单|提一个?工单|登记工单|开个工单|加个工单|做个需求)", "", t)
    t = t.strip("：:，,。 ")
    title, brief, acceptance = t, "", []
    parts = re.split(r"：|:", t, maxsplit=1)
    if len(parts) == 2 and parts[0].strip():
        title, brief = parts[0].strip(), parts[1].strip()
    if not title:
        raise FactoryError("title_empty", "没说要做什么改动", "说一句要改什么，比如「给导出功能加时间范围」")
    # 验收条件：句子里带「要求/要能/支持」的片段，一行一条
    for seg in re.split(r"；|;", brief or title):
        seg = seg.strip("。 ")
        if re.search(r"要求|要能|支持|可以选|能选|必须", seg):
            acceptance.append(seg)
    return title[:120], brief, acceptance[:6]


def _reply_status(svc: FactoryService, pid: str) -> str:
    project = svc.get_project(pid)
    tickets = project.get("tickets") or []
    if not tickets:
        return f"「{project.get('name') or pid}」还没有工单。"
    running = [t for t in tickets if t.get("status") in RUNNING_STATUS]
    gates = [t for t in tickets if t.get("status") == "awaiting_gate"]
    blocked = [t for t in tickets if t.get("status") == "blocked"]
    ready = [t for t in tickets if t.get("status") == "ready_to_merge"]
    merged = [t for t in tickets if t.get("status") == "merged"]
    lines = [f"「{project.get('name') or pid}」共 {len(tickets)} 单，"
             f"在跑 {len(running)}、待你复核 {len(gates)}、阻塞 {len(blocked)}、"
             f"可合并 {len(ready)}、已合并 {len(merged)}。"]
    for group, label in ((running, "在跑"), (gates, "待复核"), (blocked, "阻塞"), (ready, "可合并")):
        for t in group[:3]:
            why = ""
            if label == "阻塞" and t.get("status") == "blocked":
                why = ""
            lines.append(f"· {'在跑' if label=='在跑' else label}：{t['id']}「{t.get('title')}」"
                         f"（{STAGE_LABEL.get(t.get('stage') or '', '') or t.get('stage')}）")
    return "\n".join(lines)


def _reply_status_any(svc: FactoryService) -> str:
    """首页没说项目时的总览：每个项目一行，别逼用户先选项目。"""
    lines = []
    for p in svc.list_projects():
        tickets = p.get("tickets") or []
        running = sum(1 for t in tickets if t.get("status") in RUNNING_STATUS)
        gates = sum(1 for t in tickets if t.get("status") == "awaiting_gate")
        blocked = sum(1 for t in tickets if t.get("status") == "blocked")
        ready = sum(1 for t in tickets if t.get("status") == "ready_to_merge")
        lines.append(f"· 「{p.get('name') or p['id']}」{len(tickets)} 单：在跑 {running}、"
                     f"待复核 {gates}、阻塞 {blocked}、可合并 {ready}")
    if not lines:
        return "一个项目都没有，先在下面点「新建项目」。"
    return "各项目状态：\n" + "\n".join(lines)


def handle(svc: FactoryService, text: str, pid: str = "", actor: str = "local") -> dict:
    """执行一句话，返回 {reply, actions, ticket, refresh}。"""
    raw = _norm(text)
    if not raw:
        raise FactoryError("empty_command", "说一句话我再动手", "比如：" + _EXAMPLES[0])
    act = detect(raw)
    if not act:
        raise FactoryError("not_understood", "这句话我没认出要做什么",
                           "能这么写：" + "；".join(_EXAMPLES[:4]))

    # 预算和 issue 是项目级操作，不需要先认工单
    if act == "budget":
        target = _find_project(svc, pid, raw)
        m = re.search(r"(\d+)", raw)
        if not m:
            raise FactoryError("budget_missing", "没说改成几次", "比如「预算改成10」")
        n = int(m.group(1))
        svc.update_project(target, {"budget": n})
        return {"reply": f"「{target}」每次预算已改成 {n} 轮。", "actions": [{"op": "budget", "ok": True}],
                "refresh": True}
    if act in {"issues_pull", "issues_sync"}:
        target = _find_project(svc, pid, raw)
        if act == "issues_pull":
            res = svc.gitee_issues(target, "open")
            nums = [f"#{x.get('number')} {x.get('title')}" for x in (res.get("issues") or [])][:8]
            total = len(res.get("issues") or [])
            reply = (f"Gitee 上有 {total} 条未关闭 issue。" + ("\n" + "\n".join(nums) if nums else "")) \
                if total else "Gitee 上没有未关闭的 issue。"
            reply += "\n要导入就说「导入 #12」，或者直接在项目页点「拉取」。"
            return {"reply": reply, "actions": [{"op": "issues_pull", "ok": True}], "refresh": False}
        res = svc.sync_all_issues(target, actor=actor)
        return {"reply": f"已同步：更新 {res.get('updated', 0)} 条，本地改动冲突 {res.get('conflicts', 0)} 条，"
                         f"失败 {res.get('failed', 0)} 条。",
                "actions": [{"op": "issues_sync", "ok": True}], "refresh": True}

    if act == "status":
        try:
            project_pid = _find_project(svc, pid, raw)
            reply = _reply_status(svc, project_pid)
        except FactoryError as exc:
            if exc.code != "project_ambiguous":
                raise
            reply = _reply_status_any(svc)
        return {"reply": reply, "actions": [{"op": "status", "ok": True}], "refresh": False}

    project_pid = _find_project(svc, pid, raw)

    if act == "create":
        title, brief, acceptance = _title_and_brief(raw)
        made = svc.create_ticket(project_pid, {"title": title, "brief": brief, "acceptance": acceptance},
                                 actor=actor)
        tid = made["id"]
        reply = f"已建工单 {tid}「{title}」。"
        if acceptance:
            reply += f"\n验收 {len(acceptance)} 条：" + "；".join(acceptance)
        # 建完直接开工，跟页面上「登记」按钮的行为一致
        try:
            svc.start_attempt(project_pid, tid, actor=actor)
            reply += "\n已开工，从需求分析开始跑；跑完会停在你复核的闸门。"
        except FactoryError as exc:
            reply += f"\n还没开工：{exc.message}（{exc.hint}）"
        return {"reply": reply, "actions": [{"op": "create", "ok": True, "ticket": tid}],
                "ticket": tid, "refresh": True}

    ticket = _find_ticket(svc, project_pid, raw)
    if not ticket:
        raise FactoryError("ticket_missing", "这个项目里没有工单", "先在首页建一条")
    tid = ticket["id"]
    title = f"{tid}「{ticket.get('title')}」"

    if act == "cancel":
        res = svc.cancel_attempt(project_pid, tid, actor=actor)
        return {"reply": f"已强制终止 {title} 的当前这一轮，这轮作废，随时可以再跑。",
                "actions": [{"op": "cancel", "ok": True}], "ticket": tid, "refresh": True,
                "_status": res["ticket"].get("status")}

    if act == "run":
        note = ""
        m = re.search(r"^(?:继续跑|接着跑)", raw)
        body = {"actor": actor}
        if m:
            body["resume"] = True
        res = svc.start_attempt(project_pid, tid, body, actor=actor)
        return {"reply": f"{title} 已开工：第 {res['attempt']['attempt']} 轮，"
                         f"「{STAGE_LABEL.get(res['attempt'].get('stage') or '', '')}」。",
                "actions": [{"op": "run", "ok": True}], "ticket": tid, "refresh": True}

    if act == "pause":
        svc.set_hold(project_pid, tid, True, actor=actor)
        return {"reply": f"{title} 已设为暂停自动推进：本轮跑完不再往下走。",
                "actions": [{"op": "pause", "ok": True}], "ticket": tid, "refresh": True}

    if act == "resume":
        svc.set_hold(project_pid, tid, False, actor=actor)
        return {"reply": f"{title} 已恢复自动推进。", "actions": [{"op": "resume", "ok": True}],
                "ticket": tid, "refresh": True}

    if act in {"approve", "reject"}:
        if ticket.get("status") != "awaiting_gate":
            raise FactoryError("gate_pending", f"{title} 现在不在复核闸门",
                               "只有「待复核」的工单能通过或退回")
        stage = _stage_of(raw) or str((ticket.get("gate") or {}).get("stage") or "")
        note = ""
        if act == "reject":
            note = re.sub(r"^(退回|打回|重做)[：:，, ]*", "", raw)
            note = re.sub(r".*(需求分析|方案设计|设计|分析).*?[：:，, ]", "", note) or note
            if not note.strip():
                raise FactoryError("note_empty", "退回得写清哪里不行", "比如「打回需求分析，理由：边界没写清」")
        svc.stage_gate(project_pid, tid, act, note=note, actor=actor)
        nx = "方案设计" if stage == "analysis" else ("开发" if stage == "design" else "")
        reply = (f"{title} 的「{STAGE_LABEL.get(stage) or '当前段'}」已通过"
                 + (f"，进入「{nx}」。" if nx and act == "approve" else "。")) if act == "approve" \
            else f"{title} 已退回重做「{STAGE_LABEL.get(stage) or '当前段'}」。"
        return {"reply": reply, "actions": [{"op": act, "ok": True, "stage": stage}],
                "ticket": tid, "refresh": True}

    if act == "note":
        body_text = re.sub(r"^.*?(补充需求|补个需求|加个需求|需求补充|补充点)[：:，, ]*", "", raw).strip()
        if not body_text:
            raise FactoryError("note_empty", "补充点内容为空", "比如「给这单补充需求：还要支持批量导入」")
        svc.add_note(project_pid, tid, {"text": body_text, "rerun": True}, actor=actor)
        return {"reply": f"{title} 已补上需求点「{body_text}」，并按新口径重跑一轮。",
                "actions": [{"op": "note", "ok": True}], "ticket": tid, "refresh": True}

    if act == "rewind":
        stage = _stage_of(raw) or "analysis"
        note = re.sub(r"^.*?(打回|重做|回到)[^：:，,]*[：:，, ]*", "", raw).strip() or raw
        svc.rewind(project_pid, tid, stage, note, actor=actor)
        return {"reply": f"{title} 已打回「{STAGE_LABEL.get(stage)}」重做。",
                "actions": [{"op": "rewind", "ok": True}], "ticket": tid, "refresh": True}

    if act == "merge":
        svc.merge(project_pid, tid, actor=actor)
        return {"reply": f"{title} 已合并进基线。", "actions": [{"op": "merge", "ok": True}],
                "ticket": tid, "refresh": True}

    raise FactoryError("not_understood", "这句话我没认出要做什么", "能这么写：" + "；".join(_EXAMPLES[:4]))


def prompt_templates() -> list[dict]:
    """首页快捷提示词：每条都是一个真能跑的动作。"""
    return [
        {"label": "建工单并开工", "text": "给导出功能建个工单，要求能选时间范围"},
        {"label": "看看现在卡在哪", "text": "现在有哪些在跑、哪些卡住了"},
        {"label": "重跑卡住的单", "text": "把卡住的那单再跑一轮"},
        {"label": "停掉正在跑的", "text": "停掉正在跑的那单"},
        {"label": "通过需求分析", "text": "通过这单的需求分析，进方案设计"},
        {"label": "打回需求分析", "text": "把这单打回需求分析，理由：边界没写清"},
        {"label": "改预算", "text": "项目预算改成10"},
        {"label": "同步 issue", "text": "同步一下 gitee 上的 issue"},
    ]

