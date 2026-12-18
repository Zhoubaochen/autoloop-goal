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
import threading
import time
from pathlib import Path
from typing import Any

from .msg_en import STAGE_EN as EN_STAGE
from .service import RUNNING_STATUS, STAGE_LABEL, FactoryError, FactoryService
from . import lab

# 认动作：先认动词，动作之间互不吞并（顺序就是优先级）
_ACTS = [
    # 「有几个项目」这种问法必须先认：下面 status 的「哪些/有什么」会把它抢成查工单
    ("projects_list", r"有几个项目|几个项目|哪些项目|什么项目|项目列表|项目清单"
                      r"|项目.{0,6}(?:有?哪些|有?几个|列表|清单)"),
    # 目标和自动化这两块放在最前面：它们的动词（开工、启用、跑一下）跟工单动作重叠，
    # 放到后面会被工单的「开工」「状态」先吃掉，结果总是操作到工单上。
    ("rule_run", r"(?:试?跑|执行|触发|跑一下).{0,20}(?:规则|自动化)|(?:规则|自动化).{0,12}(?:试?跑|执行|触发|跑一下)"),
    ("rule_delete", r"(?:删|删除|清掉).{0,24}(?:规则|自动化)|(?:规则|自动化).{0,12}(?:删|删除|清掉)"),
    ("rule_create", r"(?:新建|建|加|创建|做个).{0,8}(?:规则|自动化|定时任务)"),
    ("rule_enable", r"(?:启用|打开|开启|恢复).{0,24}(?:规则|自动化)|(?:规则|自动化).{0,12}(?:启用|打开|开启|恢复)"),
    ("rule_disable", r"(?:停用|禁用|关闭|关掉).{0,24}(?:规则|自动化)|(?:规则|自动化).{0,12}(?:停用|禁用|关闭|关掉)"),
    ("rules_list", r"(?:有哪些|列出|看看|查看|列一下).{0,12}(?:自动化|规则)"),
    ("goal_delete", r"(?:删|删除|清掉).{0,10}目标"),
    ("goal_create", r"(?:建|新建|创建|加|定).{0,4}个?目标|目标.{0,4}(?:定一下|写下|新建)"
                    r"|检查(?:命令|脚本)\s*[是为：:]"),
    ("goal_run", r"目标.{0,10}(?:开工|开跑|开始跑|执行|跑起来|跑一轮)|(?:开工|执行|跑一轮|跑起来).{0,6}目标"),
    ("goal_approve", r"目标.{0,10}(?:通过|采纳)|(?:通过|采纳).{0,6}目标"),
    ("goal_reject", r"目标.{0,10}(?:打回|退回|不通过)"),
    ("goal_verify", r"目标.{0,8}验收|验收.{0,6}目标"),
    ("goal_list", r"目标.{0,6}(?:状态|进度|有哪些|情况)|(?:有哪些|列出|看看).{0,6}目标"),
    # 工单动作：先认可执行动词，再认查询：否则「把卡住的那单再跑一轮」会被「卡住」抢成查询
    ("cancel", r"强制终止|终止|停止|停掉|停下|别跑了|中断这轮|取消这轮|杀掉"),
    ("delete", r"删掉|删除|删了|清掉|清理掉"),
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


def _project_ids(svc: FactoryService) -> list[str]:
    return [p["id"] for p in svc.list_projects()]


def _project_exists(svc: FactoryService, pid: str) -> bool:
    """id 里带中文、斜杠之类会让 store 直接抛 ValueError：这里统一当成「没这个项目」。"""
    if not pid:
        return False
    try:
        return bool(svc.store.load_project(pid))
    except Exception:  # noqa: BLE001 - 非法 id 不该把对话打崩
        return False


def _find_project(svc: FactoryService, pid: str, text: str) -> str:
    """只按真 id 认项目。显示名不做匹配：两个项目显示名撞车或近似时，按名字会打错项目。"""
    projects = svc.list_projects()
    if pid and any(p["id"] == pid for p in projects):
        return pid
    if len(projects) == 1:
        return projects[0]["id"]
    for p in projects:
        if p["id"] in text:
            return p["id"]
    if not projects:
        raise FactoryError("project_missing", "一个项目都没有", "先在首页新建一个项目")
    raise FactoryError("project_ambiguous", "没说是哪个项目",
                       "带上项目 id 再说一遍，现场有：" + "、".join(_project_ids(svc)))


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


# 删除是不可逆的：对话里要两步，先说清删什么，等人回一句「确认删除」才真动手。
# 待确认状态放在进程内存里，按人分开，3 分钟不说话就作废。
_PENDING: dict[str, dict] = {}
_PENDING_TTL = 180
_CONFIRM_RE = re.compile(r"(确认|确定|是的|对的|执行|可以|嗯|删)")
_CANCEL_RE = re.compile(r"(不删|别删|取消|算了|先不|不要删)")


def _pending_of(actor: str) -> dict:
    item = _PENDING.get(actor or "local") or {}
    if item and time.time() - float(item.get("at") or 0) > _PENDING_TTL:
        _PENDING.pop(actor or "local", None)
        return {}
    return item


def _start_delete(svc: FactoryService, pid: str, args: dict, raw: str,
                  ticket_id: str, actor: str) -> dict:
    """第一步：认清楚要删什么、把影响说全，然后等人确认。"""
    want_ticket = str((args or {}).get("ticket") or "").strip()
    by_word = re.search(r"工单|这单|那单|单子", raw)
    kind = "ticket" if want_ticket or (by_word and "项目" not in raw) else "project"
    if kind == "ticket":
        project_pid = _pick_project(svc, pid, args, raw)
        ticket = _pick_ticket(svc, project_pid, args, ticket_id, raw) if not want_ticket \
            else svc.store.load_ticket(project_pid, want_ticket)
        if not ticket:
            raise FactoryError("ticket_missing", "没说删哪条工单",
                               "带上工单 id 或标题，比如「删掉 t_123 这单」")
        _PENDING[actor or "local"] = {"kind": "ticket", "pid": project_pid,
                                      "tid": ticket["id"], "at": time.time()}
        return {"reply": _l(
            f"要删的是 {project_pid} 里的 {ticket['id']}「{ticket.get('title')}」，"
            f"它的轮次记录和产物一起没，删了没法恢复。\n回一句「确认删除」我就删；"
            f"不想删就说「算了」。",
            f'About to delete {ticket["id"]} "{ticket.get("title")}" in {project_pid}; '
            f"its runs and artifacts go with it and this cannot be undone.\n"
            f'Say "confirm delete" and I will do it; say "never mind" to skip.'),
                "actions": [], "refresh": False, "_confirm": "delete"}
    project_pid = _pick_project(svc, pid, args, raw)
    project = svc.get_project(project_pid) or {}
    tickets = project.get("tickets") or []
    running = [t["id"] for t in tickets if t.get("status") in RUNNING_STATUS]
    _PENDING[actor or "local"] = {"kind": "project", "pid": project_pid, "at": time.time()}
    reply = _l(
        f"要删的是项目「{project.get('name') or project_pid}」（{project_pid}），"
        f"连它下面 {len(tickets)} 张工单的记录一起删，仓库和分支不动。",
        f'About to delete project "{project.get("name") or project_pid}" ({project_pid}); '
        f"all {len(tickets)} tickets under it go too. The repo and branches stay untouched.")
    if running:
        reply += _l(
            f"\n现在还有 {len(running)} 单在跑（{', '.join(running)}），删之前会先拦住，你要先「强制终止」。",
            f"\n{len(running)} tickets are still running ({', '.join(running)}); "
            f"that blocks the delete, so stop them first.")
    reply += _l("\n回一句「确认删除」我就删；不想删就说「算了」。",
                '\nSay "confirm delete" and I will do it; say "never mind" to skip.')
    return {"reply": reply, "actions": [], "refresh": False, "_confirm": "delete"}


def _start_lab_delete(act: str, args: dict, raw: str, pid: str, actor: str) -> dict:
    """目标/规则的删除第一步：只说清要删哪个、删了会丢什么，等人回「确认删除」。"""
    if act == "goal_delete":
        g = lab.goal_lookup(args, raw)
        _PENDING[actor or "local"] = {"kind": "goal", "gid": g["id"], "at": time.time()}
        return {"reply": _l(
            f"要删的是目标「{g['title']}」（{g['id']}），它跑过的轮次、证据和归档记录一起没，"
            f"删了没法恢复。\n回一句「确认删除」我就删；不想删就说「算了」。",
            f'About to delete goal "{g["title"]}" ({g["id"]}); its runs, evidence and archive '
            f"record go with it and this cannot be undone.\n"
            f'Say "confirm delete" and I will do it; say "never mind" to skip.'),
                "actions": [], "refresh": False, "_confirm": "delete"}
    name = lab.rule_lookup(args, raw)
    _PENDING[actor or "local"] = {"kind": "rule", "rule": name, "at": time.time()}
    return {"reply": _l(
        f"要删的是自动化规则「{name}」，它的配置会从 rules.json 里去掉，"
        f"已经跑出来的任务记录不动。\n回一句「确认删除」我就删；不想删就说「算了」。",
        f'About to delete automation rule "{name}"; its config is removed from rules.json, '
        f"existing job records stay.\n"
        f'Say "confirm delete" and I will do it; say "never mind" to skip.'),
            "actions": [], "refresh": False, "_confirm": "delete"}


def _run_delete(svc: FactoryService, item: dict, actor: str) -> dict:
    kind = item.get("kind")
    if kind == "goal":
        return lab.delete_goal(str(item.get("gid") or ""))
    if kind == "rule":
        return lab.delete_rule(str(item.get("rule") or ""))
    pid, tid = str(item.get("pid") or ""), str(item.get("tid") or "")
    if kind == "ticket":
        ticket = svc.store.load_ticket(pid, tid)
        if not ticket:
            raise FactoryError("ticket_missing", f"工单 {tid} 已经不在了", "刷新列表看看")
        svc.delete_ticket(pid, tid, actor=actor)
        return {"reply": _l(f"已删掉工单 {tid}「{ticket.get('title')}」。",
                            f'Deleted ticket {tid} "{ticket.get("title")}".'),
                "actions": [{"op": "delete", "ok": True}],
                "ticket": tid, "refresh": True}
    project = svc.store.load_project(pid)
    if not project:
        raise FactoryError("project_missing", f"项目 {pid} 已经不在了", "刷新列表看看")
    res = svc.delete_project(pid, actor=actor)
    return {"reply": _l(f"已删掉项目 {pid}「{project.get('name') or pid}」，连同 {res.get('tickets', 0)} 张工单记录。",
                        f'Deleted project {pid} "{project.get("name") or pid}" '
                        f'together with {res.get("tickets", 0)} tickets.'),
            "actions": [{"op": "delete", "ok": True}], "refresh": True}


_CHATTER_RE = re.compile(r"^(好的|好的呀|收到|没问题|明白了|我这就|我现在|我来|马上|稍等|请稍等)"
                         r"[，,。！!~～ ]*")


def _strip_chatter(reply: str) -> str:
    """去掉 Agent 的客套开场（「好的，我现在帮你…」「稍等」），结果以服务事实为准。"""
    lines = [x.strip() for x in (reply or "").splitlines() if x.strip()]
    while lines:
        first = _CHATTER_RE.sub("", lines[0]).strip()
        if first:
            lines[0] = first
            break
        lines.pop(0)
    return "\n".join(lines)


_META_RE = re.compile(
    r"(?:这句话?|该句|这个?问题|该请求|此句)[^。；;！!\n]{0,24}?"
    r"(?:不对应(?:任何)?(?:具体)?(?:动作|操作)|不涉及任何(?:动作|操作)"
    r"|没有(?:对应|匹配)(?:任何)?(?:的)?(?:具体)?(?:动作|操作)"
    r"|不属于(?:任何)?(?:具体)?(?:动作|操作)|不是(?:一个)?(?:具体)?(?:动作|操作))"
    r"[，,。；;！!：:\s]*")

_RESTATE_RE = re.compile(
    r"^(?:这句话|该句|用户(?:这句话)?|你这句话)[^，,。；;\n]{0,26}?"
    r"(?:在问|问的是|是想问|想问|的意思是|是在问)[^，,。；;\n]{0,26}[，,；;：:]\s*")

_BARE_META_RE = re.compile(
    r"(?:不对应|不涉及|没有(?:对应|匹配)|不属于|不是)[^。；;！!\n]{0,10}(?:动作|操作)")


def _strip_meta(reply: str) -> str:
    """剥掉 Agent 解释自己「这句话不对应任何动作」的内部话术。

    模型会照着 prompt 里 none 的说明原样复述，人看到的就成了一句自我说明，
    而不是答案。这类句子先删干净；删空了由调用方兜底。
    """
    s = str(reply or "").strip()
    if not s:
        return ""
    s = _META_RE.sub("", s)
    s = _RESTATE_RE.sub("", s)
    s = s.strip()
    if _BARE_META_RE.search(s):  # 整句就是「不对应任何具体动作」，没有可留的内容
        return ""
    return s


def _l(zh: str, en: str) -> str:
    """回复文案按界面语言给一份：英文界面别把中文句子甩给人看。"""
    try:
        from autoloop import i18n
        return en if i18n.is_en() else zh
    except Exception:  # noqa: BLE001
        return zh


def _reply_status(svc: FactoryService, pid: str) -> str:
    project = svc.get_project(pid)
    tickets = project.get("tickets") or []
    name = project.get("name") or pid
    if not tickets:
        return _l(f"「{name}」还没有工单。", f'"{name}" has no tickets yet.')
    running = [t for t in tickets if t.get("status") in RUNNING_STATUS]
    waiting = [t for t in tickets if t.get("status") == "waiting"]
    gates = [t for t in tickets if t.get("status") == "awaiting_gate"]
    blocked = [t for t in tickets if t.get("status") == "blocked"]
    ready = [t for t in tickets if t.get("status") == "ready_to_merge"]
    merged = [t for t in tickets if t.get("status") == "merged"]
    lines = [_l(
        f"「{name}」共 {len(tickets)} 单，"
        f"在跑 {len(running)}、排队 {len(waiting)}、待你复核 {len(gates)}、"
        f"阻塞 {len(blocked)}、可合并 {len(ready)}、已合并 {len(merged)}。",
        f'"{name}": {len(tickets)} tickets — running {len(running)}, queued {len(waiting)}, '
        f'awaiting review {len(gates)}, blocked {len(blocked)}, mergeable {len(ready)}, '
        f'merged {len(merged)}.')]
    if waiting and running:
        lines.append(_l(
            f"（同时在跑的上限是 {svc.max_runs} 个，排队的会等前面的跑完自动开工）",
            f"(concurrency limit is {svc.max_runs}; queued ones start as earlier runs finish)"))
    groups = ((running, _l("在跑", "running")), (waiting, _l("排队", "queued")),
              (gates, _l("待复核", "awaiting review")), (blocked, _l("阻塞", "blocked")),
              (ready, _l("可合并", "mergeable")))
    for group, label in groups:
        for t in group[:3]:
            stage = _l(STAGE_LABEL.get(t.get('stage') or '', '') or str(t.get('stage') or ''),
                       EN_STAGE.get(t.get('stage') or '', ''))
            if group is waiting:
                pos = _l(f" 第 {t.get('queue_pos')} 位", f", queue #{t.get('queue_pos')}")
            else:
                pos = ""
            lines.append(f"· {label}: {t['id']} \"{t.get('title')}\" ({stage}{pos})")
    return "\n".join(lines)


def _reply_projects(svc: FactoryService) -> dict:
    """「有几个项目」：直接报项目清单，别绕成一句「这句话不对应任何动作」。"""
    projects = svc.list_projects()
    if not projects:
        return {"reply": _l("工厂里还没有项目，先在「软件工厂」页加一个。",
                            "No projects yet — add one on the Software Factory page."),
                "actions": [], "refresh": False}
    head = _l(f"现在有 {len(projects)} 个项目。",
              f"There are {len(projects)} projects.")
    return {"reply": head + "\n" + _reply_status_any(svc),
            "actions": [{"op": "projects_list", "ok": True}], "refresh": False}


def _reply_status_any(svc: FactoryService) -> str:
    """首页没说项目时的总览：每个项目一行，别逼用户先选项目。"""
    lines = []
    for p in svc.list_projects():
        tickets = p.get("tickets") or []
        running = sum(1 for t in tickets if t.get("status") in RUNNING_STATUS)
        waiting = sum(1 for t in tickets if t.get("status") == "waiting")
        gates = sum(1 for t in tickets if t.get("status") == "awaiting_gate")
        blocked = sum(1 for t in tickets if t.get("status") == "blocked")
        ready = sum(1 for t in tickets if t.get("status") == "ready_to_merge")
        lines.append(_l(
            f"· 「{p.get('name') or p['id']}」{len(tickets)} 单：在跑 {running}、"
            f"排队 {waiting}、待复核 {gates}、阻塞 {blocked}、可合并 {ready}",
            f"· \"{p.get('name') or p['id']}\" {len(tickets)} tickets: running {running}, "
            f"queued {waiting}, awaiting review {gates}, blocked {blocked}, mergeable {ready}"))
    if not lines:
        return _l("一个项目都没有，先在下面点「新建项目」。",
                  'No projects yet — click "New project" below first.')
    return _l("各项目状态：\n", "By project:\n") + "\n".join(lines)


def _fix_project_id(svc: FactoryService, plan: dict, raw: str, pid: str,
                    ticket_id: str, actor: str, agent: str = "",
                    history: list[dict] | None = None, emit=None) -> dict:
    """Agent 的 project 必须是真 id。填了显示名就让它带真 id 重说一遍，不按名字糊。"""
    want = str(plan.get("project") or "").strip()
    if not want or _project_exists(svc, want):
        return plan
    ids = "、".join(_project_ids(svc)) or "（还没有项目）"
    correction = (f"project 写成了「{want}」，它不是任何项目的 id。"
                  f"project 只能原样填这些 id：{ids}；显示名、名字片段都不行，也不许编。")
    try:
        fixed = _ask_guarded(svc, raw, pid, ticket_id, actor, correction=correction,
                             agent=agent, history=history, emit=emit)
    except FactoryError as exc:
        if exc.code == "chat_busy":
            raise
        raise FactoryError("project_id_unknown", f"Agent 把项目写成了「{want}」，本机没有这个 id",
                           f"现场的项目 id 是：{ids}；要不要在下拉框里先选项目再问？")
    except Exception:  # noqa: BLE001
        raise FactoryError("project_id_unknown", f"Agent 把项目写成了「{want}」，本机没有这个 id",
                           f"现场的项目 id 是：{ids}；要不要在下拉框里先选项目再问？")
    still = str(fixed.get("project") or "").strip()
    if still and not _project_exists(svc, still):
        raise FactoryError("project_id_unknown", f"Agent 还是把项目写成「{still}」，本机没有这个 id",
                           f"现场的项目 id 是：{ids}")
    return fixed


# 一句话一次：同一个人连着发十句会让十个命令行 Agent 一起起进程，机器直接卡死。
# 这里只挡「还在理解中」的重复请求，不排队，回一句人话让他等。
_CHAT_GUARD = threading.Lock()
_CHAT_BUSY: set[str] = set()


def _ask_guarded(svc: FactoryService, raw: str, pid: str, ticket_id: str,
                 actor: str, correction: str = "", agent: str = "",
                 history: list[dict] | None = None, emit=None) -> dict:
    """同一个人的 Agent 调用串行：重复请求直接拒绝，不排队堆进程。"""
    actor_key = actor or "local"
    with _CHAT_GUARD:
        if actor_key in _CHAT_BUSY:
            raise FactoryError("chat_busy", "上一句还在让 Agent 理解",
                               "等它回完再发；连着发只会一起卡住这台机器", 429)
        _CHAT_BUSY.add(actor_key)
    # Agent 吐一行就推一行：界面上能看到它正在读现场、正在想，而不是干等
    on_line = (lambda line: emit("log", {"line": line})) if emit else None
    try:
        return ask_agent(svc, raw, pid, ticket_id, actor,
                         correction=correction, agent=agent,
                         history=history, on_line=on_line)
    finally:
        with _CHAT_GUARD:
            _CHAT_BUSY.discard(actor_key)


def handle(svc: FactoryService, text: str, pid: str = "", actor: str = "local",
           use_agent: bool = False, ticket_id: str = "", agent: str = "",
           history: list[dict] | None = None, emit=None) -> dict:
    """执行一句话，返回 {reply, actions, ticket, refresh}。

    默认走 Agent：把这句话连同「页面上有什么、工单现在什么状态」一起交给配置的
    Agent，由它吐出 {action, args, reply} 的计划，再由这里按白名单执行。
    Agent 拿不到（没配置/超时/吐不出 JSON）才退回关键词识别，并在回复里说明。

    history 是这段对话的前几轮（会话页才传）；emit(kind, data) 用来把进度推给页面，
    kind 有 stage（一句话进度）、log（Agent 原始输出行）、action（执行了哪一步）。
    """
    def say(text_: str) -> None:
        if emit:
            try:
                emit("stage", {"text": text_})
            except Exception:  # noqa: BLE001 - 推不动进度不影响执行
                pass

    raw = _norm(text)
    if not raw:
        raise FactoryError("empty_command", "说一句话我再动手", "比如：" + _EXAMPLES[0])
    # 删除的第二步：上一句已经问过「确认删除」了，这句就是在回答
    item = _pending_of(actor)
    if item:
        if _CANCEL_RE.search(raw):
            _PENDING.pop(actor or "local", None)
            return {"reply": _l("好，不删了，什么都没动。",
                                "Fine, nothing deleted — no changes made."),
                    "actions": [], "refresh": False}
        if len(raw) <= 24 and _CONFIRM_RE.search(raw):
            _PENDING.pop(actor or "local", None)
            return _run_delete(svc, item, actor)
    plan = None
    via = ""
    if use_agent:
        say(_l(f"交给 {agent or '默认 Agent'} 理解这句话…",
               f"Handing this to {agent or 'the default agent'}…"))
        try:
            plan = _ask_guarded(svc, raw, pid, ticket_id, actor, agent=agent,
                                history=history, emit=emit)
        except FactoryError as exc:
            if exc.code == "chat_busy":  # 上一次还在理解，这句不排队，直接告诉人
                raise
            if exc.code == "agent_unknown":
                # 人选了个不存在的 Agent：说清楚，别悄悄退回关键词
                raise
            hint = str(getattr(exc, "hint", "") or "").strip()
            via = _l(f"Agent 没接上（{exc}" + (f"；{hint}" if hint else "") + "）",
                     f"agent unavailable ({exc}" + (f"; {hint}" if hint else "") + ")")
        except Exception as exc:  # noqa: BLE001 - Agent 挂了不该让对话整条死掉
            hint = str(getattr(exc, "hint", "") or "").strip()
            via = _l(f"Agent 没接上（{exc}" + (f"；{hint}" if hint else "") + "）",
                     f"agent unavailable ({exc}" + (f"; {hint}" if hint else "") + ")")
    if plan:
        plan = _fix_project_id(svc, plan, raw, pid, ticket_id, actor, agent=agent,
                               history=history, emit=emit)
        act = str(plan.get("action") or "")
        if act and act not in _PLAN_ACTIONS:
            # Agent 自造动作名：给它一次纠正机会，再不行就按「没听懂」处理，绝不瞎执行
            try:
                plan = _ask_guarded(svc, raw, pid, ticket_id, actor,
                                    correction=f"动作「{act}」不存在，action 只能是："
                                               + "、".join(sorted(_PLAN_ACTIONS)),
                                    agent=agent, history=history, emit=emit)
                act = str(plan.get("action") or "")
            except FactoryError as exc:
                if exc.code == "chat_busy":
                    raise
                act = ""
            except Exception:  # noqa: BLE001
                act = ""
            if act not in _PLAN_ACTIONS:
                raise FactoryError("agent_bad_action", f"Agent 给的动作「{act or '空'}」不在白名单里",
                                   "只允许：" + "、".join(sorted(_PLAN_ACTIONS)))
        if act == "none":
            if re.search(r"删|清掉|清理掉", raw):
                act = "delete"
            else:
                said = _strip_meta(str(plan.get("reply") or ""))
                return {"reply": said or _l(
                    "这句我没听出要做什么。想查状态、建单、跑一轮、同步 issue，"
                    "或者问有哪些项目，直接说就行。",
                    "I could not tell what to do with that. Ask for status, create a ticket, "
                    "run a round, sync issues, or ask which projects exist."),
                        "actions": [], "refresh": False, "_via": "agent"}
        if act not in _PLAN_ACTIONS:
            raise FactoryError("agent_bad_action", f"Agent 给的动作「{act}」不在白名单里",
                               "只允许：" + "、".join(sorted(_PLAN_ACTIONS)))
        say(_l(f"懂了，执行 {act}…", f"Got it — running {act}…"))
        res = _exec(svc, act, raw, plan, pid, actor, ticket_id)
        res["_via"] = "agent"
        if res.get("_confirm"):
            # 删除要先问人确认：这一句只说明「要删什么」，不能把 Agent 的「我这就删」拼接上去
            return res
        said = _strip_meta(_strip_chatter(str(plan.get("reply") or "")))
        # 目标和自动化这两类，回复本身就是结论；Agent 那句「我来列出…」只会把结果盖住。
        # projects_list 同理：清单第一行就说清有几个了，再来一句「目前有 2 个项目」就是重复。
        if said and act not in lab.GOAL_RULES_ACTS and act != "projects_list" \
                and said not in res["reply"]:
            res["reply"] = said + "\n" + res["reply"]
        return res
    act = detect(raw)
    if not act:
        if re.search(r"删|清掉|清理掉", raw):
            act = "delete"
        elif "预算" in raw:
            return {"reply": _l(
                "预算限制已经去掉了：想跑多少轮就多少轮，不想跑了就点「强制终止」。",
                "The round budget is gone: run as many rounds as you want, "
                'and hit "Force stop" when you are done.'), "actions": [], "refresh": False}
        else:
            raise FactoryError("not_understood", "这句话我没认出要做什么",
                               (via + "\n" if via else "") + "能这么写：" + "；".join(_EXAMPLES[:4]))
    res = _exec(svc, act, raw, {}, pid, actor, ticket_id)
    if via:
        res["reply"] += _l(f"\n（{via}，这句是按关键词认出来的）",
                          f"\n({via}; matched by keywords, no agent)")
    return res


def _exec(svc: FactoryService, act: str, raw: str, args: dict, pid: str,
          actor: str, ticket_id: str = "") -> dict:
    # 目标和自动化走另一套服务/文件，跟工单无关：先分出去，别让下面的项目解析把它们带偏
    if act in lab.GOAL_RULES_ACTS:
        if act in {"goal_delete", "rule_delete"}:
            return _start_lab_delete(act, args, raw, pid, actor)
        default_cwd = ""
        if pid and _project_exists(svc, pid):
            try:
                default_cwd = str((svc.get_project(pid) or {}).get("repo") or "")
            except Exception:  # noqa: BLE001
                default_cwd = ""
        if not default_cwd:
            # 会话页没选项目：只有一个项目时就用它的仓库，别让人为了建目标再报一遍路径
            try:
                projects = svc.list_projects()
                if len(projects) == 1:
                    default_cwd = str(projects[0].get("repo") or "")
            except Exception:  # noqa: BLE001
                default_cwd = ""
        res = lab.dispatch(act, args, raw, default_cwd, actor)
        if res is not None:
            return res
    # 预算已经取消：不再限制轮次，什么时候停由人按「强制终止」决定
    if "预算" in raw and not args:
        return {"reply": _l(
            "预算限制已经去掉了：想跑多少轮就多少轮，不想跑了就点「强制终止」。",
            "The round budget is gone: run as many rounds as you want, "
            'and hit "Force stop" when you are done.'), "actions": [], "refresh": False}
    if act in {"issues_pull", "issues_sync"}:
        target = _pick_project(svc, pid, args, raw)
        if act == "issues_pull":
            res = svc.gitee_issues(target, "open")
            nums = [f"#{x.get('number')} {x.get('title')}" for x in (res.get("issues") or [])][:8]
            total = len(res.get("issues") or [])
            reply = _l(
                f"Gitee 上有 {total} 条未关闭 issue。" + ("\n" + "\n".join(nums) if nums else ""),
                f"Gitee has {total} open issues." + ("\n" + "\n".join(nums) if nums else "")) \
                if total else _l("Gitee 上没有未关闭的 issue。", "Gitee has no open issues.")
            reply += _l("\n要导入就说「导入 #12」，或者直接在项目页点「拉取」。",
                        '\nSay "import #12" to pull one in, or click "Fetch" on the project page.')
            return {"reply": reply, "actions": [{"op": "issues_pull", "ok": True}], "refresh": False}
        res = svc.sync_all_issues(target, actor=actor)
        return {"reply": _l(
            f"已同步：更新 {res.get('updated', 0)} 条，本地改动冲突 {res.get('conflicts', 0)} 条，"
            f"失败 {res.get('failed', 0)} 条。",
            f"Synced: {res.get('updated', 0)} updated, "
            f"{res.get('conflicts', 0)} local-edit conflicts, {res.get('failed', 0)} failed."),
                "actions": [{"op": "issues_sync", "ok": True}], "refresh": True}

    if act == "projects_list":
        return _reply_projects(svc)

    if act == "status":
        try:
            project_pid = _pick_project(svc, pid, args, raw)
            reply = _reply_status(svc, project_pid)
        except FactoryError as exc:
            if exc.code not in {"project_ambiguous", "project_missing"}:
                raise
            reply = _reply_status_any(svc)
        return {"reply": reply, "actions": [{"op": "status", "ok": True}], "refresh": False}

    if act == "delete":
        return _start_delete(svc, pid, args, raw, ticket_id, actor)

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
        reply = _l(f"已建工单 {tid}「{title}」。", f'Created ticket {tid} "{title}".')
        if acceptance:
            reply += _l(f"\n验收 {len(acceptance)} 条：" + "；".join(acceptance),
                        f"\nAcceptance ({len(acceptance)}): " + "; ".join(acceptance))
        # 建单不偷偷开工：跟页面「登记」按钮一致，开工要人再说一句
        reply += _l("\n还没开工：说「开工」或点这一单的「跑一轮」，从需求分析开始。",
                    '\nNot started yet: say "run it" or click "Run a round" on this ticket '
                    "to begin with analysis.")
        return {"reply": reply, "actions": [{"op": "create", "ok": True, "ticket": tid}],
                "ticket": tid, "refresh": True}

    ticket = _pick_ticket(svc, project_pid, args, ticket_id, raw)
    if not ticket:
        raise FactoryError("ticket_missing", "这个项目里没有工单", "先在首页建一条")
    tid = ticket["id"]
    title = _l(f"{tid}「{ticket.get('title')}」", f'{tid} "{ticket.get("title")}"')

    if act == "cancel":
        res = svc.cancel_attempt(project_pid, tid, actor=actor)
        if res.get("from_queue"):
            return {"reply": _l(f"{title} 还在排队、没真跑，已经从队里撤下来了（回到未开工）。",
                                f"{title} was still queued and never ran; pulled it out "
                                "(back to not started)."),
                    "actions": [{"op": "cancel", "ok": True}], "ticket": tid, "refresh": True,
                    "_status": res["ticket"].get("status")}
        return {"reply": _l(f"已强制终止 {title} 的当前这一轮，这轮作废，随时可以再跑。",
                            f"Force-stopped the current run of {title}; it is void, "
                            "and you can run again any time."),
                "actions": [{"op": "cancel", "ok": True}], "ticket": tid, "refresh": True,
                "_status": res["ticket"].get("status")}

    if act == "run":
        note = ""
        m = re.search(r"^(?:继续跑|接着跑)", raw)
        body = {"actor": actor}
        if m or args.get("resume"):
            body["resume"] = True
        res = svc.start_attempt(project_pid, tid, body, actor=actor)
        if res.get("queued"):
            return {"reply": _l(
                f"{title} 已排进队列：第 {res.get('queue_pos')} 位，"
                f"现在有 {res.get('running')} 个在跑（上限 {res.get('cap')} 个），"
                f"前面的跑完就自动开工。不想等了说「终止」就撤下来。",
                f"{title} queued at #{res.get('queue_pos')}; "
                f"{res.get('running')} running now (limit {res.get('cap')}). "
                'It starts automatically as earlier runs finish. Say "stop" to pull it out.'),
                    "actions": [{"op": "run", "ok": True, "queued": True}], "ticket": tid,
                    "refresh": True, "_status": res["ticket"].get("status")}
        return {"reply": _l(
            f"{title} 已开工：第 {res['attempt']['attempt']} 轮，"
            f"「{STAGE_LABEL.get(res['attempt'].get('stage') or '', '')}」。",
            f"{title} started: run {res['attempt']['attempt']}, "
            f"{EN_STAGE.get(res['attempt'].get('stage') or '', '')}."),
            "actions": [{"op": "run", "ok": True}], "ticket": tid, "refresh": True}

    if act == "pause":
        svc.set_hold(project_pid, tid, True, actor=actor)
        return {"reply": _l(f"{title} 已设为暂停自动推进：本轮跑完不再往下走。",
                            f"{title} set to pause: auto-advance stops after this run."),
                "actions": [{"op": "pause", "ok": True}], "ticket": tid, "refresh": True}

    if act == "resume":
        svc.set_hold(project_pid, tid, False, actor=actor)
        return {"reply": _l(f"{title} 已恢复自动推进。", f"{title} auto-advance resumed."),
                "actions": [{"op": "resume", "ok": True}],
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
        cur = _l(STAGE_LABEL.get(stage) or "当前段", EN_STAGE.get(stage) or "current stage")
        nx = {"analysis": "design", "design": "dev"}.get(stage, "")
        if act == "approve":
            reply = _l(f"{title} 的「{cur}」已通过",
                       f'{title}: "{cur}" approved')
            if nx and act == "approve":
                reply += _l(f"，进入「{STAGE_LABEL.get(nx)}」。", f'; moving on to "{EN_STAGE[nx]}".')
            else:
                reply += _l("。", ".")
        else:
            reply = _l(f"{title} 已退回重做「{cur}」。", f'{title} sent back to redo "{cur}".')
        return {"reply": reply, "actions": [{"op": act, "ok": True, "stage": stage}],
                "ticket": tid, "refresh": True}

    if act == "note":
        body_text = str(args.get("text") or "").strip() or re.sub(
            r"^.*?(补充需求|补个需求|加个需求|需求补充|补充点)[：:，, ]*", "", raw).strip()
        if not body_text:
            raise FactoryError("note_empty", "补充点内容为空", "比如「给这单补充需求：还要支持批量导入」")
        svc.add_note(project_pid, tid, {"text": body_text, "rerun": True}, actor=actor)
        return {"reply": _l(f"{title} 已补上需求点「{body_text}」，并按新口径重跑一轮。",
                            f'{title}: added requirement "{body_text}" and reran a round.'),
                "actions": [{"op": "note", "ok": True}], "ticket": tid, "refresh": True}

    if act == "rewind":
        stage = str(args.get("stage") or "").strip() or _stage_of(raw) or "analysis"
        note = str(args.get("note") or "").strip() or re.sub(
            r"^.*?(打回|重做|回到)[^：:，,]*[：:，, ]*", "", raw).strip() or raw
        svc.rewind(project_pid, tid, stage, note, actor=actor)
        cur = _l(STAGE_LABEL.get(stage), EN_STAGE.get(stage) or stage)
        return {"reply": _l(f"{title} 已打回「{cur}」重做。", f'{title} sent back to redo "{cur}".'),
                "actions": [{"op": "rewind", "ok": True}], "ticket": tid, "refresh": True}

    if act == "merge":
        svc.merge(project_pid, tid, actor=actor)
        return {"reply": _l(f"{title} 已合并进基线。", f"{title} merged into the base branch."),
                "actions": [{"op": "merge", "ok": True}],
                "ticket": tid, "refresh": True}

    raise FactoryError("not_understood", "这句话我没认出要做什么", "能这么写：" + "；".join(_EXAMPLES[:4]))


_PLAN_ACTIONS = {
    "status", "create", "run", "cancel", "pause", "resume", "delete",
    "approve", "reject", "note", "rewind", "merge",
    "issues_pull", "issues_sync", "none", "projects_list",
    "goal_list", "goal_create", "goal_run", "goal_verify", "goal_approve",
    "goal_reject", "goal_delete",
    "rules_list", "rule_create", "rule_enable", "rule_disable", "rule_run",
    "rule_delete",
}

_ACTION_DOC = """- status：查工单状态/进度/有哪些在跑/卡在哪
- projects_list：问有几个项目/有哪些项目/项目清单，args: {}
- create：建工单，args: {"project", "title", "brief", "acceptance": ["..."]}
- run：真的跑一轮/开工/重跑（要花 Agent 成本），args: {"project", "ticket", "resume": true|false}
- cancel：强制终止当前这一轮，args: {"project", "ticket"}
- delete：删项目或删工单（不可逆，执行前会问人确认），args: {"project", "ticket"}（删项目时不要填 ticket）
- pause / resume：只是「自动推进」开关（暂停/恢复连锁），不跑新一轮；args: {"project", "ticket"}
- approve：复核通过（分析/设计闸门），args: {"project", "ticket", "stage"}
- reject：复核退回重做，args: {"project", "ticket", "stage", "note"（必须写清哪里不行）}
- note：补充需求点并重跑，args: {"project", "ticket", "text"}
- rewind：把工单打回前一段重做，args: {"project", "ticket", "stage", "note"}
- merge：把 PR 合并进基线，args: {"project", "ticket"}
- issues_pull：列出 Gitee 上未关闭 issue，args: {"project"}
- issues_sync：同步 Gitee issue 到本地，args: {"project"}

目标和自动化（跟工单是两套东西，别混）：
- goal_list：查目标状态/进度，args: {}
- goal_create：建目标，args: {"title", "outcome"（目标说明/验收口径）, "cwd"（绝对路径，可省，省了用当前项目的仓库）}
- goal_run：开始跑一个目标，args: {"goal": "目标id或标题片段"}
- goal_verify：对目标跑验收，args: {"goal"}
- goal_approve / goal_reject：目标验收通过后拍板通过归档 / 打回重跑，args: {"goal", "note"}
- goal_delete：删目标（不可逆，先问人），args: {"goal"}
- rules_list：列出自动化规则，args: {}
- rule_create：新建自动化规则，args: {"rule"（名字，可省）, "prompt"（这条规则要干什么，必填）, "cron"（如 "0 9 * * *"，可省）}
- rule_enable / rule_disable：启用/停用一条规则，args: {"rule": "规则名"}
- rule_run：立刻手动跑一次规则，args: {"rule": "规则名"}
- rule_delete：删规则（不可逆，先问人），args: {"rule": "规则名"}
- none：这句只是询问、闲聊或信息不够，不需要动数据。此时 reply 就按同事的口吻把答案说清楚：
  能用手上现场（项目、工单、目标、规则）回答就直接答；实在不够就只问缺的那一样。
  不要在 reply 里解释你的判断过程，不要出现「动作」「执行」「none」「不对应任何动作」这类内部词。"""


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
    try:
        lines.extend(lab.context_lines())
    except Exception:  # noqa: BLE001 - 读不到目标/规则就少写两行现场，不该让整句失败
        pass
    return "\n".join(lines) or "（还没有任何项目）"


def _prompt(text: str, ctx: str, history: list[dict] | None = None) -> str:
    told = ""
    turns = [h for h in (history or []) if str(h.get("content") or "").strip()]
    if turns:
        lines = []
        for h in turns[-12:]:
            who = "用户" if h.get("role") == "user" else "系统"
            said = " ".join(str(h.get("content") or "").split())
            lines.append(f"{who}：{said[:300]}")
        told = ("这段对话之前说过（「这个」「它」「继续」指的就是这里面的东西）：\n"
                + "\n".join(lines) + "\n\n")
    return (
        told +
        "用户刚刚在软件工厂页面说了一句：\n"
        f"「{text}」\n\n"
        "你要判断他想在工厂里做哪个动作。只输出一个 JSON 对象，不要解释、不要代码块、不要多余文字。\n"
        "reply 字段必须写，是给用户看的一句中文确认或说明。\n\n"
        "可用动作：\n" + _ACTION_DOC + "\n\n"
        "输出格式：{\"action\":\"动作名\", \"project\":\"项目id\", \"ticket\":\"工单id\", "
        "\"stage\":\"analysis|design|dev|test|merge\", \"title\":\"\", \"brief\":\"\", "
        "\"acceptance\":[], \"note\":\"\", \"text\":\"\", \"resume\":false, \"reply\":\"一句中文\"}\n"
        "只填这个动作需要的字段，其余省略；id 优先用下面现场里的真 id。\n"
        "project 必须原样填现场里「项目 xxx」的那个 id，不许填显示名、名字片段或自己编。\n"
        "否定句按语义走：『不通过、别合并、先不暂停』不是要执行那个动作。\n"
        "action 只能用上面列出的英文名（" + "、".join(sorted(_PLAN_ACTIONS)) + "），不许自造新词。\n"
        "拿不准就用 none，并在 reply 里说清缺什么信息，不要瞎执行。\n\n"
        "当前现场：\n" + ctx
    )


def _loose_plan(text: str) -> dict | None:
    """兜底：模型吐的是 {action:status,reply:ok} 这种没引号的半 JSON。

    只认 action —— 它有白名单，猜错也执行不了；reply 尽力取到「,」或「}」为止。
    """
    m = re.search(r'action\s*["\']?\s*[:=]\s*["\']?([A-Za-z_]+)', text)
    if not m:
        return None
    plan: dict = {"action": m.group(1)}
    r = re.search(r'reply\s*["\']?\s*[:=]\s*["\']?([^\n}]*?)\s*(?:"\s*,|\s*}|$)', text)
    if r and r.group(1).strip():
        plan["reply"] = r.group(1).strip().strip('"').strip()
    return plan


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
    # 严格 JSON 拿不到（opencode 常见：{action:status,reply:ok}），再宽松捞一次
    loose = _loose_plan(text)
    if loose:
        return loose
    return None


def ask_agent(svc: FactoryService, text: str, pid: str = "", ticket_id: str = "",
              actor: str = "local", timeout: int = 300, correction: str = "",
              agent: str = "", history: list[dict] | None = None,
              on_line=None) -> dict:
    """把这一句交给「对话用 Agent」，拿回 {action,...} 计划；Agent 不在就把异常抛出去。

    Agent 只负责理解这句话，不许它直接动数据：执行一律回到本模块的白名单动作。
    history 是这段对话的前几轮，让它能接住「这个」「继续」；on_line 拿来把 Agent
    正在打的行实时推给页面，不然页面只能干等几十秒。
    """
    ctx = _context(svc, pid, ticket_id)
    prompt = _prompt(text, ctx, history=history)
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
    agent = agent or ("chat-agent" if "chat-agent" in svc.agents else "")
    if agent and agent not in svc.agents and agent != getattr(svc, "agent_name", ""):
        chatty = [n for n, c in (svc.agents or {}).items() if (c or {}).get("chat") is True]
        raise FactoryError("agent_unknown", f"没有叫「{agent}」的 Agent",
                           "能用来对话的有：" + ("、".join(chatty) or "（一个都没配）"))
    res = svc._agent(shim, cwd, f"chat-{int(time.time() * 1000)}", agent=agent,
                     timeout=timeout, on_line=on_line)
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
    if pid and _project_exists(svc, pid):
        return pid
    want = str((args or {}).get("project") or "").strip()
    if want:
        # Agent 可能填显示名：只认真 id，认不出就让它重说，绝不按名字糊过去
        if _project_exists(svc, want):
            return want
        raise FactoryError("project_id_unknown", f"「{want}」不是本机项目的 id",
                           "用现场列表里的 id，比如：" + "、".join(_project_ids(svc)[:5]))
    try:
        return _find_project(svc, pid, raw)
    except FactoryError:
        if pid and _project_exists(svc, pid):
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
        {"label": "看看目标", "text": "现在目标都有哪些，跑到哪了"},
        {"label": "跑一个目标", "text": "把「周报自动化」那个目标开工"},
        {"label": "建自动化", "text": "新建一条自动化规则：每天九点检查构建失败并汇总"},
    ]


