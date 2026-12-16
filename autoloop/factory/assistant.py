"""一句话操作软件工厂。

不做「猜你要干嘛」的黑箱：先按动作用正则认出来，再解析参数（哪条工单、哪个项目、
改成什么），最后直接调 service 的既有接口。认不出来就老老实实说没听懂并给例子，
而不是含糊地回一句「已处理」。

动作一览（都是页面上真有的按钮，没有额外造能力）：
  status 查状态 / create 建工单 / run 跑一轮 / cancel 强制终止 / pause 暂停 / resume 恢复
  approve 通过 / reject 退回 / note 补需求 / rewind 打回前段 / merge 合并
  issues 拉取 issue / sync 同步 issue
"""
from __future__ import annotations

import json
import re
import tempfile
import time
from pathlib import Path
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
    "同步一下 gitee 上的 issue",
]


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


_NEG = re.compile(r"(?:先不|不要|不用|不必|别|不|未|没)[^，。！？;；]{0,4}$")


def _negated(text: str, at: int) -> bool:
    """关键字前面紧跟否定词时不算命中：不通过、别合并、先不合并、别停。"""
    return bool(_NEG.search(text[:at]))


def detect(text: str) -> str:
    """认动作。没认出来返回空串。"""
    t = _norm(text)
    for act, pat in _ACTS:
        for m in re.finditer(pat, t, re.I):
            if _negated(t, m.start()):
                continue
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
                       "带上项目名或 id 再说一遍，比如「autoloop-ui 那单再跑一轮」")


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


def _delete_guidance(text: str) -> str:
    """删除不做成对话动作：只告诉人在哪儿点，别让 Agent 猜着重删。"""
    if "删" not in text:
        return ""
    if "项目" in text:
        return ("删除项目我不代劳：首页项目卡右上角的 × 就是删项目，会连工单记录一起删。"
                "有工单在跑会先拦住，先在详情页点「强制终止」。")
    if "工单" in text or "这单" in text or "那单" in text:
        return ("删工单我也不代劳：在工单详情右上角点「删除工单」，在跑的先「强制终止」。")
    return ""


def _strip_chatter(reply: str) -> str:
    """去掉 Agent 的客套开场（「好的，我现在帮你…」「稍等」），结果以服务事实为准。"""
    lines = [x.strip() for x in (reply or "").splitlines() if x.strip()]
    while len(lines) > 1 and re.match(r"^(好的|好的呀|收到|没问题|我来|我这就|我现在|马上|稍等|请稍等)", lines[0]):
        lines.pop(0)
    return "\n".join(lines)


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


def handle(svc: FactoryService, text: str, pid: str = "", actor: str = "local",
           use_agent: bool = False, ticket_id: str = "") -> dict:
    """执行一句话，返回 {reply, actions, ticket, refresh}。

    默认走 Agent：把这句话连同「页面上有什么、工单现在什么状态」一起交给配置的
    Agent，由它吐出 {action, args, reply} 的计划，再由这里按白名单执行。
    Agent 拿不到（没配置/超时/吐不出 JSON）才退回关键词识别，并在回复里说明。
    """
    raw = _norm(text)
    if not raw:
        raise FactoryError("empty_command", "说一句话我再动手", "比如：" + _EXAMPLES[0])
    plan = None
    via = ""
    if use_agent:
        try:
            plan = ask_agent(svc, raw, pid, ticket_id, actor)
        except Exception as exc:  # noqa: BLE001 - Agent 挂了不该让对话整条死掉
            hint = str(getattr(exc, "hint", "") or "").strip()
            via = f"Agent 没接上（{exc}" + (f"；{hint}" if hint else "") + "）"
    if plan:
        act = str(plan.get("action") or "")
        if act and act not in _PLAN_ACTIONS:
            # Agent 自造动作名：给它一次纠正机会，再不行就按「没听懂」处理，绝不瞎执行
            try:
                plan = ask_agent(svc, raw, pid, ticket_id, actor,
                                 correction=f"动作「{act}」不存在，action 只能是："
                                            + "、".join(sorted(_PLAN_ACTIONS)))
                act = str(plan.get("action") or "")
            except Exception:  # noqa: BLE001
                act = ""
            if act not in _PLAN_ACTIONS:
                raise FactoryError("agent_bad_action", f"Agent 给的动作「{act or '空'}」不在白名单里",
                                   "只允许：" + "、".join(sorted(_PLAN_ACTIONS)))
        if act == "none":
            hint = _delete_guidance(raw)
            return {"reply": hint or str(plan.get("reply") or "这句没对上任何动作，换个说法。"),
                    "actions": [], "refresh": False, "_via": "agent"}
        if act not in _PLAN_ACTIONS:
            raise FactoryError("agent_bad_action", f"Agent 给的动作「{act}」不在白名单里",
                               "只允许：" + "、".join(sorted(_PLAN_ACTIONS)))
        res = _exec(svc, act, raw, plan, pid, actor, ticket_id)
        res["_via"] = "agent"
        said = _strip_chatter(str(plan.get("reply") or ""))
        if said and said not in res["reply"]:
            res["reply"] = said + "\n" + res["reply"]
        return res
    act = detect(raw)
    if not act:
        hint = _delete_guidance(raw)
        if hint:
            return {"reply": hint, "actions": [], "refresh": False}
        if "预算" in raw:
            return {"reply": "预算限制已经去掉了：想跑多少轮就多少轮，不想跑了就点「强制终止」。",
                    "actions": [], "refresh": False}
        raise FactoryError("not_understood", "这句话我没认出要做什么",
                           (via + "\n" if via else "") + "能这么写：" + "；".join(_EXAMPLES[:4]))
    res = _exec(svc, act, raw, {}, pid, actor, ticket_id)
    if via:
        res["reply"] += f"\n（{via}，这句是按关键词认出来的）"
    return res


def _exec(svc: FactoryService, act: str, raw: str, args: dict, pid: str,
          actor: str, ticket_id: str = "") -> dict:
    # 预算已经取消：不再限制轮次，什么时候停由人按「强制终止」决定
    if "预算" in raw and not args:
        return {"reply": "预算限制已经去掉了：想跑多少轮就多少轮，不想跑了就点「强制终止」。",
                "actions": [], "refresh": False}
    if act in {"issues_pull", "issues_sync"}:
        target = _pick_project(svc, pid, args, raw)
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
            project_pid = _pick_project(svc, pid, args, raw)
            reply = _reply_status(svc, project_pid)
        except FactoryError as exc:
            if exc.code != "project_ambiguous":
                raise
            reply = _reply_status_any(svc)
        return {"reply": reply, "actions": [{"op": "status", "ok": True}], "refresh": False}

    project_pid = _pick_project(svc, pid, args, raw)

    if act == "create":
        title = str(args.get("title") or "").strip()
        brief = str(args.get("brief") or "").strip()
        acceptance = [str(x).strip() for x in (args.get("acceptance") or []) if str(x).strip()]
        if not title:
            title, brief, acceptance = _title_and_brief(raw)
        made = svc.create_ticket(project_pid, {"title": title, "brief": brief, "acceptance": acceptance},
                                 actor=actor)
        tid = made["id"]
        reply = f"已建工单 {tid}「{title}」。"
        if acceptance:
            reply += f"\n验收 {len(acceptance)} 条：" + "；".join(acceptance)
        # 建单不偷偷开工：跟页面「登记」按钮一致，开工要人再说一句
        reply += "\n还没开工：说「开工」或点这一单的「跑一轮」，从需求分析开始。"
        return {"reply": reply, "actions": [{"op": "create", "ok": True, "ticket": tid}],
                "ticket": tid, "refresh": True}

    ticket = _pick_ticket(svc, project_pid, args, ticket_id, raw)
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
        if m or args.get("resume"):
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
        stage = str(args.get("stage") or "").strip() or _stage_of(raw) or str((ticket.get("gate") or {}).get("stage") or "")
        note = ""
        if act == "reject":
            note = str(args.get("note") or "").strip()
            if not note:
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
        body_text = str(args.get("text") or "").strip() or re.sub(
            r"^.*?(补充需求|补个需求|加个需求|需求补充|补充点)[：:，, ]*", "", raw).strip()
        if not body_text:
            raise FactoryError("note_empty", "补充点内容为空", "比如「给这单补充需求：还要支持批量导入」")
        svc.add_note(project_pid, tid, {"text": body_text, "rerun": True}, actor=actor)
        return {"reply": f"{title} 已补上需求点「{body_text}」，并按新口径重跑一轮。",
                "actions": [{"op": "note", "ok": True}], "ticket": tid, "refresh": True}

    if act == "rewind":
        stage = str(args.get("stage") or "").strip() or _stage_of(raw) or "analysis"
        note = str(args.get("note") or "").strip() or re.sub(
            r"^.*?(打回|重做|回到)[^：:，,]*[：:，, ]*", "", raw).strip() or raw
        svc.rewind(project_pid, tid, stage, note, actor=actor)
        return {"reply": f"{title} 已打回「{STAGE_LABEL.get(stage)}」重做。",
                "actions": [{"op": "rewind", "ok": True}], "ticket": tid, "refresh": True}

    if act == "merge":
        svc.merge(project_pid, tid, actor=actor)
        return {"reply": f"{title} 已合并进基线。", "actions": [{"op": "merge", "ok": True}],
                "ticket": tid, "refresh": True}

    raise FactoryError("not_understood", "这句话我没认出要做什么", "能这么写：" + "；".join(_EXAMPLES[:4]))


_PLAN_ACTIONS = {
    "status", "create", "run", "cancel", "pause", "resume",
    "approve", "reject", "note", "rewind", "merge",
    "issues_pull", "issues_sync", "none",
}

_ACTION_DOC = """- status：查状态/进度/有哪些在跑/卡在哪
- create：建工单，args: {"project", "title", "brief", "acceptance": ["..."]}
- run：真的跑一轮/开工/重跑（要花 Agent 成本），args: {"project", "ticket", "resume": true|false}
- cancel：强制终止当前这一轮，args: {"project", "ticket"}
- pause / resume：只是「自动推进」开关（暂停/恢复连锁），不跑新一轮；args: {"project", "ticket"}
- approve：复核通过（分析/设计闸门），args: {"project", "ticket", "stage"}
- reject：复核退回重做，args: {"project", "ticket", "stage", "note"（必须写清哪里不行）}
- note：补充需求点并重跑，args: {"project", "ticket", "text"}
- rewind：把工单打回前一段重做，args: {"project", "ticket", "stage", "note"}
- merge：把 PR 合并进基线，args: {"project", "ticket"}
- issues_pull：列出 Gitee 上未关闭 issue，args: {"project"}
- issues_sync：同步 Gitee issue 到本地，args: {"project"}
- none：这句话不对应任何动作，此时必须给 reply 说明为什么"""


def _context(svc: FactoryService, pid: str, tid: str) -> str:
    """给 Agent 的现场：有哪些项目、每条工单什么状态，别让它瞎猜 id。"""
    lines = []
    found = ""
    for p in svc.store.list_projects():
        lines.append(f"项目 {p.get('id')}「{p.get('name') or p.get('id')}」"
                     f" 基线={p.get('baseBranch') or '-'} 仓库={p.get('repo') or '-'}"
                     f" 需他人复核={'是' if p.get('requireHumanReview') else '否'}")
        for t in svc.store.list_tickets(p.get("id") or "")[:15]:
            ats = svc.store.list_attempts(p.get("id") or "", t.get("id") or "")
            lines.append(f"  工单 {t.get('id')}「{t.get('title')}」 状态={t.get('status')}"
                         f" 阶段={t.get('stage') or '-'} 轮次={len(ats)}")
            if tid and t.get("id") == tid and not found:
                found = f"用户当前打开的是项目「{p.get('id')}」里的工单「{tid}」"
    if pid:
        if tid:
            lines.append(f"用户这次操作的范围是项目「{pid}」，看的是工单「{tid}」")
        else:
            lines.append(f"用户在下拉框里选了项目「{pid}」，用户没明说别的项目时就按它办")
    elif found:
        lines.append(found + "，「这单」就是指它")
    return "\n".join(lines) or "（还没有任何项目）"


def _prompt(text: str, ctx: str) -> str:
    return (
        "用户刚刚在软件工厂页面说了一句：\n"
        f"「{text}」\n\n"
        "你要判断他想在工厂里做哪个动作。只输出一个 JSON 对象，不要解释、不要代码块、不要多余文字。\n"
        "reply 字段必须写，是给用户看的一句中文确认或说明。\n\n"
        "可用动作：\n" + _ACTION_DOC + "\n\n"
        "输出格式：{\"action\":\"动作名\", \"project\":\"项目id\", \"ticket\":\"工单id\", "
        "\"stage\":\"analysis|design|dev|test|merge\", \"title\":\"\", \"brief\":\"\", "
        "\"acceptance\":[], \"note\":\"\", \"text\":\"\", \"resume\":false, \"reply\":\"一句中文\"}\n"
        "只填这个动作需要的字段，其余省略；id 优先用下面现场里的真 id。\n"
        "否定句按语义走：『不通过、别合并、先不暂停』不是要执行那个动作。\n"
        "action 只能用上面列出的英文名（" + "、".join(sorted(_PLAN_ACTIONS)) + "），不许自造新词。\n"
        "拿不准就用 none，并在 reply 里说清缺什么信息，不要瞎执行。\n\n"
        "当前现场：\n" + ctx
    )


def _plan_from(output: str) -> dict | None:
    """从 Agent 输出里抠出第一个能解析的 JSON 对象。"""
    text = str(output or "")
    text = re.sub(r"```(?:json)?", "", text)
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        depth = 0
        for j in range(i, len(text)):
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        plan = json.loads(text[i:j + 1])
                    except Exception:
                        break
                    if isinstance(plan, dict) and str(plan.get("action") or ""):
                        return plan
                    break
    return None


def ask_agent(svc: FactoryService, text: str, pid: str = "", ticket_id: str = "",
              actor: str = "local", timeout: int = 120, correction: str = "") -> dict:
    """把这一句交给「对话用 Agent」，拿回 {action,...} 计划；Agent 不在就把异常抛出去。

    Agent 只负责理解这句话，不许它直接动数据：执行一律回到本模块的白名单动作。
    """
    ctx = _context(svc, pid, ticket_id)
    prompt = _prompt(text, ctx)
    if correction:
        prompt += "\n\n上一次的回复不合格：" + correction + "\n请只按上面的格式重发一次 JSON。"
    # 聊天 Agent 在一个空目录里跑，别让它翻仓库、翻工单文件：这里只要一句判断
    scratch = Path(tempfile.gettempdir()) / "autoloop-chat"
    scratch.mkdir(parents=True, exist_ok=True)
    cwd = str(scratch)
    # 提示词是多行的，而命令行 Agent（尤其 .cmd 包装）会把换行吃掉，只收到第一行。
    # 所以落成文件，只把一行「读这个文件并照做」交给它。
    task = scratch / "prompt.txt"
    task.write_text(prompt, encoding="utf-8")
    shim = (f"读取 {task} 这个文件，严格按里面的全部指令执行，"
            "判断用户那句话对应哪个动作，只输出要求的 JSON，不要任何解释。")
    agent = "chat-agent" if "chat-agent" in svc.agents else ""
    res = svc._agent(shim, cwd, f"chat-{int(time.time() * 1000)}", agent=agent, timeout=timeout)
    if not res.get("ok"):
        raise FactoryError("agent_failed", str(res.get("error") or "Agent 调用失败")[:200],
                           "检查设置页里的 Agent 是否可用", 502)
    plan = _plan_from(res.get("output") or "")
    if not plan:
        raise FactoryError("agent_no_json", "Agent 没给出可执行的 JSON 计划",
                           "它回的是：" + (str(res.get("output") or "").strip()[:120]))
    return plan


def _pick_project(svc: FactoryService, pid: str, args: dict, raw: str) -> str:
    # 界面上用户自己选的项目优先：他点了下拉框，就别让 Agent 猜成别的项目
    if pid and svc.store.load_project(pid):
        return pid
    want = str((args or {}).get("project") or "").strip()
    if want and svc.store.load_project(want):
        return want
    try:
        return _find_project(svc, pid, raw)
    except FactoryError:
        if pid and svc.store.load_project(pid):
            return pid
        raise


def _pick_ticket(svc: FactoryService, pid: str, args: dict, ticket_id: str,
                 raw: str) -> dict | None:
    want = str((args or {}).get("ticket") or "").strip() or str(ticket_id or "").strip()
    if want:
        t = svc.store.load_ticket(pid, want)
        if t:
            return t
    return _find_ticket(svc, pid, raw)


def prompt_templates() -> list[dict]:
    """首页快捷提示词：每条都是一个真能跑的动作。"""
    return [
        {"label": "建工单并开工", "text": "给导出功能建个工单，要求能选时间范围"},
        {"label": "看看现在卡在哪", "text": "现在有哪些在跑、哪些卡住了"},
        {"label": "重跑卡住的单", "text": "把卡住的那单再跑一轮"},
        {"label": "停掉正在跑的", "text": "停掉正在跑的那单"},
        {"label": "通过需求分析", "text": "通过这单的需求分析，进方案设计"},
        {"label": "打回需求分析", "text": "把这单打回需求分析，理由：边界没写清"},
        {"label": "同步 issue", "text": "同步一下 gitee 上的 issue"},
    ]

