"""日历数据：把目标截止、工单、自动化规则的下次运行、个人待办摞到同一个日期轴上。

前端只要一份 `items`，每条自带 `kind / date / time / title / url`，
点一下就能跳到它自己的页面，日历这边不复制任何对象的正文。

约定（写死在这里，免得前端各猜一套）：
- 目标：落在 `deadline` 那天，没截止日期就不上日历。
- 工单：落在 `planDate`（拖到某天就是排计划日），没排就按 `created_at` 看「什么时候进来的」。
- 自动化：按 cron 表达式算出区间内所有命中时刻，一个时刻一条，`time` 精确到分钟。
- 个人待办：落在自己的 `date` 上；repeat 不是 none 的，按区间把每次命中都摊开。
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from urllib.parse import quote

from autoloop import clock
from autoloop.config import home_dir, next_cron_time

from . import todos as todo_store

MAX_CRON_PER_RULE = 40          # 一条规则在一个区间里最多展开这么多次（每分钟跑的那种别把页面撑爆）
GOAL_STATUS_TEXT = {"met": "已达成", "not_met": "未达成", "failed": "失败",
                    "running": "运行中", "archived": "已归档"}
TICKET_STATUS_TEXT = {
    "queued": "排队", "implementing": "改代码", "ci_running": "跑门禁",
    "reviewing": "复核中", "changes_requested": "待改", "ready_to_merge": "可合并",
    "merged": "已合并", "blocked": "阻塞",
}


def parse_day(text) -> date | None:
    value = str(text or "").strip()
    if len(value) < 10:
        return None
    try:
        return datetime.strptime(value[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _goal_items(lo: date, hi: date) -> list[dict]:
    try:
        from autoloop.goal_v3.web import _svc as goal_svc
        rows = goal_svc().list()
    except Exception:  # noqa: BLE001 - 目标存储坏了，日历其余部分照常显示
        return []
    out = []
    for g in rows or []:
        if not isinstance(g, dict):
            continue
        status = str(g.get("status") or "")
        if status == "archived":
            continue
        day = parse_day(g.get("deadline"))
        if not day or not (lo <= day <= hi):
            continue
        gid = str(g.get("id") or "")
        out.append({"kind": "goal", "id": gid,
                    "title": str(g.get("title") or gid),
                    "date": day.isoformat(), "time": "",
                    "status": GOAL_STATUS_TEXT.get(status, status),
                    "meta": str(g.get("period") or ""),
                    "url": "/v3/?goal=" + gid})
    return out


def _ticket_items(lo: date, hi: date) -> list[dict]:
    try:
        from .store import FactoryStore
        store = FactoryStore(home_dir() / "factory")
        projects = store.list_projects() or []
    except Exception:  # noqa: BLE001
        return []
    out = []
    for p in projects:
        pid = str(p.get("id") or "")
        if not pid:
            continue
        pname = str(p.get("name") or pid)
        try:
            tickets = store.list_tickets(pid) or []
        except Exception:  # noqa: BLE001 - 单个项目目录坏了不该拖垮整页
            continue
        for t in tickets:
            tid = str(t.get("id") or "")
            if not tid:
                continue
            # 有计划日就按计划日排（这是「哪天动手」），没填才退回创建日
            planned = parse_day(t.get("planDate"))
            day = planned or parse_day(t.get("created_at"))
            if not day or not (lo <= day <= hi):
                continue
            status = str(t.get("status") or "")
            out.append({"kind": "ticket", "id": tid,
                        "title": str(t.get("title") or tid),
                        "date": day.isoformat(), "time": "",
                        "status": TICKET_STATUS_TEXT.get(status, status),
                        "meta": pname,
                        "planned": bool(planned),
                        "pid": pid,
                        "url": "/factory/#/p/" + pid + "/t/" + tid})
    return out


def _rule_items(lo: date, hi: date) -> list[dict]:
    """自动化规则：把区间内每一次会触发它的时刻都列出来。"""
    try:
        raw = json.loads((home_dir() / "rules.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    rules = raw.get("rules") if isinstance(raw, dict) else None
    if isinstance(rules, dict):
        rules = [{"name": n, **(v or {})} for n, v in rules.items()]
    out = []
    base = clock.now()
    tz = base.tzinfo
    start_dt = datetime(lo.year, lo.month, lo.day, tzinfo=tz)
    end_dt = datetime(hi.year, hi.month, hi.day, 23, 59, tzinfo=tz)
    for r in rules or []:
        if not isinstance(r, dict):
            continue
        name = str(r.get("name") or "").strip()
        when = r.get("when") if isinstance(r.get("when"), dict) else {}
        expr = str(when.get("cron") or "").strip()
        if not name or not expr:
            continue
        enabled = bool(r.get("enabled", True))
        cur, hits = start_dt - timedelta(minutes=1), 0
        while hits < MAX_CRON_PER_RULE:
            try:
                nxt = next_cron_time(expr, after=cur, days=400)
            except ValueError:      # 坏表达式：规则页会报，这里只是不画
                break
            if nxt is None or nxt > end_dt:
                break
            out.append({"kind": "cron", "id": name,
                        "title": name,
                        "date": nxt.date().isoformat(),
                        "time": nxt.strftime("%H:%M"),
                        "status": "" if enabled else "停用",
                        "meta": expr,
                        # 点一条就打开这条规则自己的详情，不是停在规则列表
                        "url": "/?panel=rules&rule=" + quote(name, safe="")})
            hits += 1
            cur = nxt
    return out


def _todo_items(lo: date, hi: date) -> list[dict]:
    out = []
    # 重复待办按区间展开：每天/每周的会在区间里落很多天，id 还是同一条
    for t in todo_store.expand(lo.isoformat(), hi.isoformat()):
        out.append({"kind": "todo", "id": t["id"],
                    "title": t["title"],
                    "date": t["on"], "time": t.get("time") or "",
                    # 起止时段：只有开始就画一个点，两个都有就画「09:30–11:00」
                    "timeEnd": t.get("time_end") or "",
                    # 整条停掉和「只勾掉这一次」在格子里都画成划线灰字
                    "status": "done" if (t.get("done") or t.get("skipped")) else "",
                    "skipped": bool(t.get("skipped")),
                    "note": t.get("note") or "",
                    "repeat": t.get("repeat") or "none",
                    "repeatLabel": todo_store.REPEAT_LABEL.get(t.get("repeat") or "none", ""),
                    "until": t.get("until") or "",
                    "skip": t.get("skip") or [],
                    "baseDate": t["date"],
                    "meta": "",
                    "url": "/factory/chat#tab=cal&date=" + t["on"] + "&todo=" + t["id"]})
    return out


def range_items(start: str, end: str) -> dict:
    """取 [start, end] 这区间里掉在日历上的东西（含端点）。"""
    lo = parse_day(start)
    hi = parse_day(end)
    # 只收 2026-12-22 这种整日期；`2026-12-01x` 会被 parse_day 截成 12-01，区间得严格判
    if not lo or not hi or len(str(start or "").strip()) != 10 or len(str(end or "").strip()) != 10:
        raise ValueError("start / end 要写成 2026-12-01 这种日期")
    if hi < lo:
        lo, hi = hi, lo
    if (hi - lo).days > 62:
        raise ValueError("一次最多看两个月")
    items = _goal_items(lo, hi) + _ticket_items(lo, hi) + _rule_items(lo, hi) + _todo_items(lo, hi)
    items.sort(key=lambda x: (x["date"], x["time"] or "99:99", x["kind"]))
    return {"ok": True, "start": lo.isoformat(), "end": hi.isoformat(),
            "today": clock.now().date().isoformat(), "items": items}
