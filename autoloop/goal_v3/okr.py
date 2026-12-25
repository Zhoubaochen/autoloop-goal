"""OKR 一页纸：把一个目标压成「一页能看完、并且知道该跟哪几个指标」的模型。

设计口径：
- metric 类检查是 KR（有数值、有目标值、可每月看一次）；
- command / file 类检查是「验收证据」，只判断这次做没做到，不参与趋势；
- 数值全部来自每轮 run.json 里 verify.checks[].observed（如 `62 · 条件 <= 50`），不另外采集；
- 跟进规则只回答一个问题：这一项现在需不需要人动手，为什么，下一步做什么。

对外只有三个入口：build() 出模型，render_markdown() / render_csv() 出附件。
"""

from __future__ import annotations

import csv
import io
import re
from collections import OrderedDict
from datetime import datetime, timedelta
from typing import Any

STALE_DAYS = 7
MAX_GAP_LIST = 3

OP_TEXT = {"<=": "≤", ">=": "≥", "<": "＜", ">": "＞", "==": "="}
OP_CMP = {
    "<=": lambda a, b: a <= b,
    ">=": lambda a, b: a >= b,
    "<": lambda a, b: a < b,
    ">": lambda a, b: a > b,
    "==": lambda a, b: a == b,
}
LABEL = {"pass": "已达标", "fail": "未达标", "nodata": "缺数据"}


# ---------- 小工具 ----------
def _num(text: Any) -> float | None:
    """从 observed / target 里取最后一个数字。`62 · 条件 <= 50` 取 62 而不是 50。"""
    if text is None:
        return None
    found = re.findall(r"-?\d+(?:\.\d+)?", str(text))
    if not found:
        return None
    try:
        return float(found[0]) if "·" in str(text) else float(found[-1])
    except ValueError:
        return None


def _parse_target(raw: str) -> tuple[str, float] | tuple[None, None]:
    raw = (raw or "").strip()
    m = re.match(r"^(<=|>=|<|>|==)\s*(-?\d+(?:\.\d+)?)", raw)
    if m:
        return m.group(1), float(m.group(2))
    return None, None


def _fmt(value: float | int | None, unit: str = "") -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        body = f"{value:.1f}" if abs(value - round(value)) > 1e-9 else f"{int(round(value))}"
    else:
        body = str(value)
    return f"{body}{unit}"


def _month_of(at: str) -> str:
    return (at or "")[:7] or "—"


def _days_since(at: str, now_iso: str) -> int:
    from datetime import datetime

    def parse(v: str) -> datetime | None:
        try:
            return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        except ValueError:
            return None

    a, b = parse(at), parse(now_iso)
    if not a or not b:
        return 0
    try:
        return max(0, (b - a).days)
    except TypeError:
        return 0


def _trend_text(points: list[dict], unit: str) -> str:
    """最近几次读数压成一行；重复值不重复写，避免「10.4 → 10.4 → 10.4」。"""
    recent = [round(float(p["value"]), 2) for p in points[-5:]]
    if not recent:
        return "—"
    uniq: list[float] = []
    for v in recent:
        if not uniq or uniq[-1] != v:
            uniq.append(v)
    n = len(recent)
    if len(uniq) == 1:
        body = _fmt(uniq[0], unit) + (f"（近 {n} 轮未变）" if n > 1 else "")
    else:
        body = " → ".join(_fmt(v, unit) for v in uniq)
    return f"近 {n} 轮：{body}"



def _distance(value: float, target: tuple) -> float | None:
    """到目标的距离（正数=还没到线，负数=已经越过线）。"""
    if not target[0]:
        return None
    return (value - target[1]) if target[0] in ("<=", "<") else (target[1] - value)


def _direction(points: list[dict], target: tuple, unit: str) -> dict | None:
    """最近两期相对目标的方向：closer / farther / flat。

    只比「最近两个不同时间的点」，同一个月里 run 与台账两条读数不算两期。
    差值不到目标的 2% 就当持平——台账是一笔笔记的，前后两期差一条不该说成「趋势」。
    """
    if not target[0]:
        return None
    picked: list[dict] = []
    for p in reversed(points):
        at = str(p.get("at") or "")
        if picked and str(picked[0].get("at") or "") == at:
            continue
        picked.append(p)
        if len(picked) == 2:
            break
    if len(picked) < 2:
        return None
    last, prev = picked[0], picked[1]
    d_prev, d_now = _distance(prev["value"], target), _distance(last["value"], target)
    if d_prev is None or d_now is None:
        return None
    threshold = max(abs(target[1]) * 0.02, 0.01)
    moved = d_prev - d_now  # >0 表示距离缩小
    past = "并已越过目标" if d_now <= 0 else f"还差 {_fmt(d_now, unit)}"
    if abs(moved) < threshold:
        return {
            "dir": "flat", "from": prev["value"], "to": last["value"],
            "text": f"与上一期基本持平（{_fmt(prev['value'], unit)} → {_fmt(last['value'], unit)}）",
            "text_en": (f"Flat since last period "
                        f"({_fmt(prev['value'], unit)} → {_fmt(last['value'], unit)})"),
        }
    if moved > 0:
        return {
            "dir": "closer", "from": prev["value"], "to": last["value"],
            "text": f"离目标更近了（{_fmt(prev['value'], unit)} → {_fmt(last['value'], unit)}，{past}）",
            "text_en": (f"Closer to target "
                        f"({_fmt(prev['value'], unit)} → {_fmt(last['value'], unit)}, "
                        f"{'already past it' if d_now <= 0 else 'gap ' + _fmt(d_now, unit)})"),
        }
    return {
        "dir": "farther", "from": prev["value"], "to": last["value"],
        "text": f"离目标更远了（{_fmt(prev['value'], unit)} → {_fmt(last['value'], unit)}，{past}）",
        "text_en": (f"Farther from target "
                    f"({_fmt(prev['value'], unit)} → {_fmt(last['value'], unit)}, "
                    f"{'already past it' if d_now <= 0 else 'gap ' + _fmt(d_now, unit)})"),
    }


def _gap_text(current: float | None, target: tuple, unit: str) -> str:
    """距目标：还差多少才到线，达成就写「已达成」。"""
    if current is None or not target[0]:
        return "—"
    diff = current - target[1]
    reached = OP_CMP[target[0]](current, target[1])
    if reached:
        return "已达成"
    sign = "+" if diff > 0 else "−"
    return f"{sign}{_fmt(abs(diff), unit)}"


def _gap_state(current: float | None, target: tuple) -> str:
    """距目标的状态码：met=已达线 / gap=还有差 / none=没数据或不带目标。"""
    if current is None or not target[0]:
        return "none"
    return "met" if OP_CMP[target[0]](current, target[1]) else "gap"


def _progress(base: float | None, current: float | None, target: tuple, passed: bool | None) -> int | None:
    """进度：从起点往目标走了多少。没有起点或起点已在线内时不给百分比，避免编数。"""
    if passed:
        return 100
    if base is None or current is None or not target[0]:
        return None
    span = base - target[1]
    if abs(span) < 1e-9:
        return None
    ratio = (base - current) / span
    return max(0, min(99, int(round(ratio * 100))))


def _eta(points: list[dict], target: tuple, last_at: str) -> tuple[str, str]:
    """预计达成日：只在最近走势确实朝目标走、且外推不超过 90 天时给日期，否则留 —。"""
    if not target[0] or len(points) < 3:
        return "—", ""
    recent = points[-5:]
    values = [p["value"] for p in recent]
    if len(set(values)) < 2:
        return "—", ""
    first, last = values[0], values[-1]
    moved = (last - first) if target[0] in ("<=", "<") else (first - last)
    if moved <= 0:
        return "—", ""
    try:
        t0 = datetime.fromisoformat(str(recent[0]["at"]).replace("Z", "+00:00"))
        t1 = datetime.fromisoformat(str(recent[-1]["at"]).replace("Z", "+00:00"))
    except ValueError:
        return "—", ""
    days = max(1, (t1 - t0).days)
    remaining = (last - target[1]) if target[0] in ("<=", "<") else (target[1] - last)
    if remaining <= 0:
        return "—", ""
    need = int(round(days * remaining / moved))
    if need > 90:
        return "—", f"按近 {len(recent)} 轮速度约 {need} 天"
    try:
        return (t1 + timedelta(days=need)).date().isoformat(), ""
    except OverflowError:
        return "—", ""


def _status_text(status: str, streak: int) -> str:
    if status == "pass":
        return "达标"
    if status == "nodata":
        return "待接入采集"
    return f"连续 {streak} 次未达标" if streak >= MAX_GAP_LIST else "未达标"


def _month_label(key: str, deadline: str) -> str:
    """月列头按样板表的写法：`1 月末`，落在截止月的那一列写具体日期。"""
    if deadline and key == deadline[:7]:
        return deadline
    try:
        return f"{int(key[5:7])} 月末"
    except ValueError:
        return key

# ---------- 采集 ----------
def collect(store, goal: dict) -> dict[str, dict]:
    """按检查编号收集每一轮的读数。返回 {check_id: {points:[{at,value,status,observed}], ...}}"""
    series: dict[str, dict] = {}
    runs_dir = store.goal_dir(goal["id"]) / "runs"
    numbers: list[int] = []
    if runs_dir.is_dir():
        numbers = sorted(
            int(p.name) for p in runs_dir.iterdir()
            if p.is_dir() and p.name.isdigit()
        )
    if not numbers:
        numbers = list(range(1, int(goal.get("run_no") or 0) + 1))
    for n in numbers:
        run = store.read_run(goal["id"], n)
        if not run:
            continue
        verify = run.get("verify") or {}
        for item in verify.get("checks") or []:
            cid = str(item.get("id") or "")
            if not cid:
                continue
            point = {
                "at": run.get("started_at") or run.get("ended_at") or "",
                "observed": str(item.get("observed") or ""),
                "status": str(item.get("status") or ""),
                "value": _num(item.get("observed")),
            }
            series.setdefault(cid, {"check": item, "points": []})["points"].append(point)
    return series


def _source_text(source) -> str:
    """KR 的数值打哪来，一行说清：事项名 + 周期 + 算法。"""
    if not isinstance(source, dict) or str(source.get("kind") or "") != "matter":
        return ""
    period = {"month": "月度", "week": "周度", "day": "按日"}.get(
        str(source.get("period") or "month"), str(source.get("period") or ""))
    agg = {"count": "计数", "ratio": "占比", "sum": "求和", "avg": "均值"}.get(
        str(source.get("agg") or "count"), str(source.get("agg") or "计数"))
    bits = [f"事项「{source.get('matter') or ''}」", period + agg]
    if str(source.get("agg")) == "ratio" and source.get("field"):
        bits.append(f"按「{source['field']}」判")
    return " · ".join(bits)


def _period_at(key: str) -> str:
    """周期 key → 一个 ISO 日期，好和 run 的点放在同一条时间轴上。"""
    key = str(key or "")
    try:
        if "-W" in key:
            year, week = key.split("-W")
            return datetime.fromisocalendar(int(year), int(week), 1).strftime("%Y-%m-%d")
        if len(key) == 7:
            return key + "-01"
        return key
    except (ValueError, TypeError):
        return key


def collect_matter(goal: dict, home=None) -> dict[str, dict]:
    """按 check.source 从事项台账算点位。台账是「多出来的一个来源」，不替代 run 里的读数。"""
    out: dict[str, dict] = {}
    for check in goal.get("checks") or []:
        src = check.get("source") or {}
        if str(src.get("kind") or "") != "matter":
            continue
        cid = str(check.get("id") or "")
        if not cid:
            continue
        try:
            from ..factory import matters as _m
            got = _m.aggregate(home=home, matter=str(src.get("matter") or ""),
                               agg=str(src.get("agg") or "count"),
                               period=str(src.get("period") or "month"),
                               field=str(src.get("field") or ""),
                               truthy=src.get("true"))
        except Exception as exc:                    # noqa: BLE001 - 表坏了不能连累整页
            out[cid] = {"points": [], "error": str(exc), "source": src}
            continue
        target = _parse_target(check.get("target") or "")
        points = []
        for p in got.get("points") or []:
            if p.get("value") is None:
                continue
            value = float(p["value"])
            status = ""
            if target[0]:
                status = "pass" if OP_CMP[target[0]](value, target[1]) else "fail"
            points.append({
                "at": _period_at(p["key"]), "value": value,
                "observed": f"{p['value']} · {p['key']} {src.get('matter') or ''}".strip(),
                "status": status, "src": "matter", "rows": p.get("rows"),
            })
        out[cid] = {"points": points, "meta": got, "source": src}
    return out


def build(store, goal: dict, now_iso: str, home=None) -> dict:
    checks = goal.get("checks") or []
    series = collect(store, goal)
    ledgers = collect_matter(goal, home)
    krs: list[dict] = []
    evidence: list[dict] = []

    for check in checks:
        cid = str(check.get("id") or "")
        entry = series.get(cid) or {"points": []}
        points = [p for p in entry["points"] if p["value"] is not None]
        ledger = ledgers.get(cid)
        if ledger and ledger["points"]:
            # run 的点在前、台账的点在后：同一个月两边都有时，台账（表里的真实记录）覆盖
            points = sorted(points + ledger["points"], key=lambda x: str(x.get("at") or ""))
        unit = str(check.get("unit") or "")
        target = _parse_target(check.get("target") or "")
        base = {
            "id": cid,
            "title": check.get("description") or check.get("cmd") or cid,
            "type": check.get("type") or "command",
            "rule": check.get("cmd") or "",
            "guardrail": check.get("guardrail") or "",
            "target_raw": check.get("target") or "",
            "unit": unit,
            "source": check.get("source") or None,
            "source_text": _source_text(check.get("source")),
            "ledger_error": (ledger or {}).get("error") or "",
        }
        if check.get("type") == "metric":
            if points:
                first, last = points[0]["value"], points[-1]["value"]
                passed = None
                if target[0]:
                    passed = OP_CMP[target[0]](last, target[1])
                streak = 0
                for p in reversed(points):
                    if p["status"] == "pass":
                        break
                    streak += 1
                row = dict(base)
                row.update({
                    "base": first, "current": last,
                    "base_text": _fmt(first, unit), "current_text": _fmt(last, unit),
                    "target_text": (
                        f"{OP_TEXT.get(target[0], target[0])} {_fmt(target[1], unit)}"
                        if target[0] else (check.get("target") or "—")
                    ),
                    "status": "pass" if passed else ("fail" if passed is False else "nodata"),
                    "streak": streak,
                    "last_at": points[-1]["at"],
                    "trace": _trend_text(points, unit),
                    "points": [{"at": p.get("at"), "value": p.get("value"),
                                "src": p.get("src") or "run"} for p in points],
                    "months": OrderedDict(),
                    "follow": None,
                })
                for p in points:
                    row["months"][_month_of(p["at"])] = p["value"]
                row["gap_text"] = _gap_text(last, target, unit)
                row["gap_state"] = _gap_state(last, target)
                row["progress"] = _progress(first, last, target, passed)
                row["eta"], row["eta_hint"] = _eta(points, target, points[-1]["at"])
                row["status_text"] = _status_text(row["status"], streak)
                row["trend"] = _direction(points, target, unit)
                krs.append(row)
            else:
                row = dict(base)
                row.update({
                    "base": None, "current": None,
                    "base_text": "—", "current_text": "—",
                    "target_text": (
                        f"{OP_TEXT.get(target[0], target[0])} {_fmt(target[1], unit)}"
                        if target[0] else (check.get("target") or "—")
                    ),
                    "status": "nodata", "streak": 0, "last_at": "",
                    "trace": "—", "points": [], "months": OrderedDict(), "follow": None,
                    "trend": None,
                    "gap_text": "—", "gap_state": "none",
                    "progress": None, "eta": "—", "eta_hint": "",
                    "status_text": (
                        (f"台账里还没有「{check['source'].get('matter')}」的记录"
                         if (check.get("source") or {}).get("kind") == "matter" else "待接入采集")),
                })
                krs.append(row)
        else:
            last = entry["points"][-1] if entry["points"] else None
            item = dict(base)
            item.update({
                "status": "pass" if (last or {}).get("status") == "pass" else (
                    "fail" if last else "nodata"),
                "observed": (last or {}).get("observed") or "—",
                "last_at": (last or {}).get("at") or "",
                "status_text": "已达标" if (last or {}).get("status") == "pass" else (
                    "待接入采集" if not last else "未达标"),
            })
            evidence.append(item)

    # 跟进规则
    for row in krs:
        if not row["months"]:
            row["follow"] = {
                "level": "warn", "reason": "这项指标还没跑出过数值",
                "action": "先跑一轮验收，把起点值拿到",
                "reason_en": "This metric has never produced a number",
                "action_en": "Run one verification to capture the baseline",
            }
            continue
        idle = _days_since(row["last_at"], now_iso) if row["last_at"] else 0
        if row["status"] == "fail" and row["streak"] >= MAX_GAP_LIST:
            row["follow"] = {
                "level": "bad",
                "reason": f"连续 {row['streak']} 次未达到 {row['target_text']}",
                "action": "先定位未达标的原因，再决定是改动作还是调目标",
                "reason_en": f"Missed {row['target_text']} {row['streak']} runs in a row",
                "action_en": "Find the cause first, then decide: change the work or change the target",
            }
        elif row["status"] == "fail" and idle >= STALE_DAYS:
            row["follow"] = {
                "level": "warn",
                "reason": f"未达标且已 {idle} 天没有新数据",
                "action": "本周补一次采集，否则月度检查点会缺格",
                "reason_en": f"Off target and no new data for {idle} days",
                "action_en": "Collect once this week, or the monthly checkpoint stays empty",
            }
        elif row["status"] == "fail":
            trend = row.get("trend") or {}
            if trend.get("dir") == "closer":
                row["follow"] = {
                    "level": "info",
                    "reason": trend["text"],
                    "action": "保持现在这个做法，月度检查点照常推进",
                    "reason_en": trend["text_en"],
                    "action_en": "Keep doing what you are doing; stay on the monthly cadence",
                }
            elif trend.get("dir") == "farther":
                row["follow"] = {
                    "level": "warn",
                    "reason": trend["text"],
                    "action": "先看这两期差在哪：是哪类记录变了，还是采集漏了",
                    "reason_en": trend["text_en"],
                    "action_en": "Compare the two periods: did the records change, or did collection miss some",
                }
            else:
                row["follow"] = {
                    "level": "info", "reason": "与目标仍有差距",
                    "action": "按月度检查点推进，不用现在就动目标",
                    "reason_en": "Still short of the target",
                    "action_en": "Keep the monthly cadence; no need to touch the target yet",
                }

    for item in evidence:
        if item["status"] != "pass":
            item["follow"] = {
                "level": "warn" if item["status"] == "nodata" else "info",
                "reason": "还没有通过过" if item["status"] == "nodata" else "最近一次没通过",
                "action": "把这一项的交付物补齐再跑验收",
                "reason_en": "Never passed yet" if item["status"] == "nodata" else "Last run failed",
                "action_en": "Finish the deliverable, then verify again",
            }

    months: list[str] = []
    for row in krs:
        for m in row["months"].keys():
            if m not in months:
                months.append(m)
    months.sort()

    follow_ups = [
        {"level": r["follow"]["level"], "kr": r["id"], "title": r["title"],
         "reason": r["follow"]["reason"], "action": r["follow"]["action"],
         "reason_en": r["follow"].get("reason_en", ""), "action_en": r["follow"].get("action_en", "")}
        for r in krs if r.get("follow")
    ]

    return {
        "goal_id": goal.get("id"),
        "title": goal.get("title") or "",
        "objective": goal.get("outcome") or "",
        "period": goal.get("period") or "",
        "deadline": goal.get("deadline") or "",
        "generated_at": now_iso,
        "krs": krs,
        "months": months,
        "evidence": evidence,
        "follow_ups": follow_ups,
        "summary": {
            "kr_total": len(krs),
            "kr_pass": sum(1 for r in krs if r["status"] == "pass"),
            "kr_fail": sum(1 for r in krs if r["status"] == "fail"),
            "kr_nodata": sum(1 for r in krs if r["status"] == "nodata"),
            "need_follow": len(follow_ups),
            "runs": max([len(series.get(c.get("id"), {}).get("points") or []) for c in checks] or [0]),
        },
    }


# ---------- 导出 ----------
def render_markdown(model: dict) -> str:
    s = model["summary"]
    lines = [
        f"# {model['title']} — OKR 一页纸",
        "",
        f"周期：{model['period'] or '—'}　截止：{model['deadline'] or '—'}　"
        f"生成：{model['generated_at'][:16].replace('T', ' ')}",
        "",
        "## O｜目标",
        "",
        model["objective"] or "—",
        "",
        f"## KR｜{s['kr_total']} 条关键结果（达标 {s['kr_pass']} · 未达标 {s['kr_fail']} · 缺数据 {s['kr_nodata']}）",
        "",
        "| KR | 起点（基期） | 目标 | 判定口径 | 护栏条件 | 当前值 | 距目标 | 进度 | 预计达成日 | 状态 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in model["krs"]:
        progress = row.get("progress")
        eta = row.get("eta") or "—"
        if row.get("eta_hint"):
            eta += f"（{row['eta_hint']}）"
        lines.append(
            "| {id} {title} | {base} | {target} | {rule} | {guard} | {cur} | {gap} | {prog} | {eta} | {st} |".format(
                id=row["id"], title=row["title"].replace("|", "/"),
                base=row["base_text"], cur=row["current_text"],
                target=row["target_text"], gap=row.get("gap_text", "—"),
                prog=("—" if progress is None else f"{progress}%"),
                eta=eta,
                rule="`"+(row["rule"] or "—").replace("|", "/").replace("`", "'")+"`",
                guard=(row["guardrail"] or "—").replace("|", "/"),
                st=row.get("status_text") or LABEL.get(row["status"], row["status"]),
            )
        )

    if model["months"]:
        labels = [_month_label(m, model["deadline"]) for m in model["months"]]
        lines += ["", "## 月度检查点", "",
                  "| 指标 | 起点（基期） | " + " | ".join(labels) + " | 目标 |",
                  "| --- | --- | " + " | ".join("---" for _ in model["months"]) + " | --- |"]
        for row in model["krs"]:
            cells = [
                _fmt(row["months"].get(m), row["unit"]) if m in row["months"] else "—"
                for m in model["months"]
            ]
            lines.append("| " + row["title"].replace("|", "/") + " | " + row["base_text"]
                         + " | " + " | ".join(cells) + " | " + row["target_text"] + " |")

    lines += ["", "## 需要跟进", ""]
    if model["follow_ups"]:
        for item in model["follow_ups"]:
            lines.append(f"- [{item['level']}] {item['kr']} {item['title']}：{item['reason']} → {item['action']}")
    else:
        lines.append("没有断更或连续未通过的指标，按月度检查点推进即可。")

    if model["evidence"]:
        lines += ["", "## 验收证据（非指标项）", "",
                  "| 项 | 内容 | 条件 | 最近结果 | 状态 |",
                  "| --- | --- | --- | --- | --- |"]
        for item in model["evidence"]:
            lines.append("| {id} | {title} | {target} | {obs} | {st} |".format(
                id=item["id"], title=item["title"].replace("|", "/"),
                target=(item.get("target_raw") or "—").replace("|", "/"),
                obs=str(item["observed"]).replace("|", "/"),
                st=LABEL.get(item["status"], item["status"])))

    lines += ["", "---", "",
              "口径：KR 判据来自目标定义里的 metric 检查，数值来自每轮验收记录；",
              "建议只挑 1 条 KR 当主攻，其余作为护栏；数据由验收流程自动采集，不手工填。", ""]
    return "\n".join(lines)


def render_csv(model: dict) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "KR", "指标", "起点（基期）", "目标", "判定口径", "护栏条件", "当前值",
        "距目标", "进度", "预计达成日", "状态", "连续未通过", "最后更新", "需要跟进", "建议动作",
    ])
    for row in model["krs"]:
        follow = row.get("follow") or {}
        progress = row.get("progress")
        writer.writerow([
            row["id"], row["title"], row["base_text"], row["target_text"],
            row["rule"], row["guardrail"], row["current_text"], row.get("gap_text", "—"),
            "" if progress is None else f"{progress}%", row.get("eta") or "—",
            row.get("status_text") or LABEL.get(row["status"], row["status"]),
            row.get("streak", 0), row.get("last_at", ""),
            follow.get("reason", ""), follow.get("action", ""),
        ])
    for item in model["evidence"]:
        writer.writerow([
            item["id"], item["title"], "—", item["observed"], item.get("target_raw") or "—",
            LABEL.get(item["status"], item["status"]), 0, item.get("last_at", ""),
            (item.get("follow") or {}).get("reason", ""),
            (item.get("follow") or {}).get("action", ""),
        ])
    return buf.getvalue()
