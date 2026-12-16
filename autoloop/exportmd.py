"""把一轮执行记录导出成 Markdown：状态、规则、提问与回答、Agent 响应。

为什么要单独一个模块：导出内容要能被外部工具直接读（贴进文档、归档、给别人看），
所以格式稳定、字段固定；放在 webapp 里会和页面 JSON 混在一起，改页面容易顺手改坏导出。
"""

from __future__ import annotations

import re

from datetime import datetime, time

CHANGED_CN = {"created": "新建", "modified": "修改", "deleted": "删除", "moved": "移动"}

STATUS_CN = {
    "queued": "排队",
    "running": "运行中",
    "waiting": "等拍板",
    "done": "完成",
    "failed": "失败",
    "cancelled": "已停止",
}

_BAD_NAME = re.compile(r'[\\/:*?"<>|\r\n\t]+')
# 和页面一样，把协议回执块（```agent-autoloop {...}）藏掉：那是给程序的，不是响应内容
_RECEIPT = re.compile(r"```agent-autoloop[\s\S]*?```")


def safe_filename(name: str, fallback: str = "job") -> str:
    """文件名只留安全字符：规则名里可能有 `/`、空格、中文，别让下载变成一个怪名字。"""
    base = _BAD_NAME.sub("-", str(name or "")).strip(" .-")
    base = re.sub(r"-{2,}", "-", base)
    if not base:
        base = fallback
    return base[:80]


def strip_receipt(text: str) -> str:
    clean = _RECEIPT.sub("", str(text or ""))
    clean = re.sub(r"\n{3,}", "\n\n", clean)
    return clean.strip()


def _cell(value) -> str:
    """表格单元格：竖线会把列切坏，换行会把行切坏。"""
    return str(value or "").replace("|", "\\|").replace("\n", "<br>")


def _fence(text: str, ticks: str = "````") -> str:
    """用比正文更长的围栏，正文里带 ``` 也不会提前结束代码块。"""
    body = str(text or "").rstrip()
    while ticks in body:
        ticks += "`"
    return f"{ticks}\n{body}\n{ticks}"


def job_markdown(job, questions=None, member: str = "") -> str:
    """一轮任务的 Markdown。questions 是这一轮问过并答过的卡片（可空）。"""
    qs = list(questions or [])
    lines = [f"# 任务 {job.id}", ""]
    lines += [
        "| 项 | 值 |",
        "|---|---|",
        f"| 规则 | {_cell(job.rule)} |",
        f"| Agent | {_cell(job.agent)}"
        + (f"（{_cell(job.agent_type)}）" if getattr(job, "agent_type", "") else "") + " |",
        f"| 状态 | {STATUS_CN.get(job.status, job.status)} |",
        f"| 触发 | {_cell(getattr(job, 'trigger', ''))} / "
        f"{_cell(getattr(job, 'origin', '') or '事件触发')} |",
        f"| 事件 | {_cell(getattr(job, 'etype', ''))} / {_cell(getattr(job, 'object', ''))} |",
    ]
    _via = []
    if getattr(job, "via_ip", ""):
        _via.append(f"来源 {job.via_ip}")
    if getattr(job, "via_by", ""):
        _via.append(f"凭据 {job.via_by}")
    if _via:
        lines.append(f"| 投递来源 | {_cell(' · '.join(_via))} |")
    if getattr(job, "changed", ""):
        lines.append(f"| 变更 | {_cell(CHANGED_CN.get(job.changed, job.changed))} |")
    if getattr(job, "origin", "") == "filewatch":
        lines.append(f"| 监控目录 | {_cell(getattr(job, 'watch', '') or '全局监控目录')} |")
    lines += [
        f"| 第几跳 | {_cell(getattr(job, 'hop', 0))} |",
        f"| 创建时间 | {_cell(job.created)} |",
        f"| 更新时间 | {_cell(job.updated)} |",
    ]
    if getattr(job, "attempt", 0):
        lines.append(f"| 第几次尝试 | {_cell(job.attempt)} |")
    if member:
        lines.append(f"| 导出人 | {_cell(member)} |")
    if getattr(job, "error", ""):
        lines.append(f"| 错误 | {_cell(job.error)} |")
    lines.append("")
    lines += round_body(job, qs, level=2)

    return "\n".join(lines).rstrip() + "\n"


def round_body(job, questions=None, level: int = 2) -> list[str]:
    """一轮的正文（提问/结论/响应/提示词），不带标题行，单轮和多轮导出共用。
    level 决定小节标题的 # 数量（2 = 导出里的一级小节，3 = 多轮里的每轮小节）。"""
    qs = list(questions or [])
    h = "#" * level
    lines: list[str] = []
    if qs:
        lines += [f"{h} 本轮提问与回答", ""]
        for q in qs:
            lines.append(f"- **{q.get('title') or '（无标题）'}**")
            if q.get("text"):
                lines.append(f"  - 说明：{str(q['text']).strip()}")
            if q.get("options"):
                lines.append("  - 选项：" + " / ".join(str(o) for o in q["options"]))
            lines.append(f"  - 回答：{q.get('answer') or '（未回答）'}")
            if q.get("answered_by"):
                lines.append(f"  - 拍板人：{q.get('answered_by')}")
            if q.get("answered_ip"):
                lines.append(f"  - IP：{q.get('answered_ip')}")
        lines.append("")

    reply = (getattr(job, "reply", "") or "").strip()
    raw = (getattr(job, "output", "") or "").strip()
    body = strip_receipt(raw)
    hidden = bool(raw and body != raw)
    # 有的 Agent 把整段响应当结论返回，两段一样时只留一处，免得文件里重复一遍
    dup = bool(reply and body and (body.find(reply[:40]) == 0 or reply.find(body[:40]) == 0))
    if reply and not dup:
        lines += [f"{h} 结论", "", "（通知里显示的就是这段）", "", _fence(reply), ""]
    if body:
        lines += [f"{h} Agent 响应", ""]
        if hidden:
            lines += ["（结尾的 `agent-autoloop` 回执块已隐藏，只留正文）", ""]
        lines += [_fence(body), ""]
    elif not reply:
        lines += [f"{h} Agent 响应", "", "_这一轮没有捕获到响应内容。_", ""]

    data = getattr(job, "data", None)
    if isinstance(data, dict) and data:
        import json as _json
        try:
            pretty = _json.dumps(data, ensure_ascii=False, indent=2)
        except (TypeError, ValueError):
            pretty = str(data)
        lines += [f"{h} 投递内容（data）", "", _fence(pretty), ""]

    prompt = strip_receipt(getattr(job, "prompt", "") or "")
    if prompt:
        lines += [
            "<details>",
            "<summary>本轮提示词（展开看）</summary>",
            "",
            _fence(prompt),
            "",
            "</details>",
            "",
        ]
    return lines


def chain_markdown(job, rounds=None, member: str = "") -> str:
    """把一条任务链（多轮）整体导出成一个 Markdown。

    单轮的场景由 `job_markdown()` 负责；这里只在「>1 轮」时用，所以开头给一张概览表
    （规则/Agent/轮数/事件/投递来源），然后逐轮写正文。轮内提问只归到提问的那一轮。
    """
    rounds = list(rounds or [])
    if len(rounds) <= 1:
        only = rounds[0] if rounds else {"questions": []}
        return job_markdown(job, only.get("questions"), member=member)

    lines = [f"# 任务链 {job.id}", ""]
    first, last = rounds[0], rounds[-1]
    lines += [
        "| 项 | 值 |",
        "|---|---|",
        f"| 规则 | {_cell(job.rule)} |",
        f"| Agent | {_cell(job.agent)}"
        + (f"（{_cell(job.agent_type)}）" if getattr(job, "agent_type", "") else "") + " |",
        f"| 轮数 | {len(rounds)} |",
        f"| 事件 | {_cell(getattr(job, 'etype', ''))} / {_cell(getattr(job, 'object', ''))} |",
        f"| 触发 | {_cell(getattr(job, 'trigger', ''))} / "
        f"{_cell(getattr(job, 'origin', '') or '事件触发')} |",
    ]
    _via = []
    if getattr(job, "via_ip", ""):
        _via.append(f"来源 {job.via_ip}")
    if getattr(job, "via_by", ""):
        _via.append(f"凭据 {job.via_by}")
    if _via:
        lines.append(f"| 投递来源 | {_cell(' · '.join(_via))} |")
    lines += [
        f"| 起始 | {_cell((first.get('created') or job.created))} |",
        f"| 最近 | {_cell((last.get('updated') or job.updated))} |",
        f"| 导出人 | {_cell(member)} |" if member else "",
    ]
    lines = [x for x in lines if x != ""] + [""]

    lines += ["## 各轮概览", "", "| 轮次 | 任务 | 状态 | 结论字数 | 响应字数 | 开始 |", "|---|---|---|---|---|---|"]
    for r in rounds:
        lines.append(
            f"| 第 {_cell(r.get('round'))} 轮 | {_cell(r.get('id') or r.get('job_id'))} | "
            f"{_cell(STATUS_CN.get(r.get('status'), r.get('status')))} | "
            f"{_cell(r.get('reply_chars', len(str(r.get('reply') or ''))))} | "
            f"{_cell(r.get('output_chars', len(str(r.get('output') or ''))))} | "
            f"{_cell(r.get('created', ''))} |"
        )
    lines.append("")

    for r in rounds:
        rid = r.get("id") or r.get("job_id") or ""
        lines += [f"## 第 {r.get('round')} 轮 · {rid} · "
                  f"{STATUS_CN.get(r.get('status'), r.get('status') or '')}", ""]
        lines += [f"| 项 | 值 |", "|---|---|",
                  f"| 开始 | {_cell(r.get('created', ''))} |",
                  f"| 结束 | {_cell(r.get('updated', ''))} |"]
        if r.get("error"):
            lines.append(f"| 错误 | {_cell(r['error'])} |")
        lines.append("")
        # 每轮正文按 level=3 渲染；rounds 里是链 JSON（dict），这里用一个轻量壳子喂给 round_body
        lines += round_body(_Round(r), r.get("questions") or [], level=3)
    return "\n".join(lines).rstrip() + "\n"


class _Round:
    """把链 JSON 包成 round_body 认的属性访问，避免为导出再建一套 dataclass。"""

    def __init__(self, d: dict):
        self.reply = d.get("reply") or ""
        self.output = d.get("output") or ""
        self.prompt = d.get("prompt") or ""

def _parse_bound(value, is_end: bool = False) -> "datetime | None":
    """把 ``YYYY-MM-DD`` 或完整 ISO 时间解析成 datetime；结束只给日期时补到当天 23:59:59。"""
    if value is None or str(value).strip() == "":
        return None
    raw = str(value).strip()
    try:
        if len(raw) == 10:
            d = datetime.fromisoformat(raw).date()
            return datetime.combine(d, time(23, 59, 59) if is_end else time.min)
        return datetime.fromisoformat(raw)
    except ValueError:
        raise ValueError(f"日期格式应为 YYYY-MM-DD 或 ISO 时间，收到「{raw}」")


def _conv_time(item) -> "datetime | None":
    raw = item.get("created_at") or item.get("createdAt") or item.get("started_at") if isinstance(item, dict) else None
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def filter_conversations(conversations, start=None, end=None, title=None):
    """按起止时间与标题筛选对话记录，返回新列表，不改入参。

    - 时间边界闭区间；只给日期时，开始取 00:00:00、结束取 23:59:59。
    - 标题为不区分大小写的子串匹配，空串视为不过滤。
    - 没有时间字段的记录在给了时间条件时不算命中；日期非法抛 ValueError。
    """
    lo = _parse_bound(start)
    hi = _parse_bound(end, is_end=True)
    key = str(title or "").strip().lower()
    out = []
    for item in conversations or []:
        if not isinstance(item, dict):
            continue
        if lo or hi:
            at = _conv_time(item)
            if at is None:
                continue
            if lo and at < lo:
                continue
            if hi and at > hi:
                continue
        if key:
            name = item.get("title") or item.get("name") or item.get("subject") or ""
            if key not in str(name).lower():
                continue
        out.append(item)
    return out

