"""根据现有定时任务，给一个尽量不撞车的 cron 建议。

不是猜一个固定值：扫描未来 7 天已有 cron 的命中时间，按「前后 30 分钟
不要撞车」给候选时段打分；同等条件下优先 9:00–18:00 的工作时段。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from . import clock
from .config import cron_matches, upcoming_cron_times


def suggest_cron(existing: list[str], now: datetime | None = None) -> dict:
    """返回 {cron, reason, times, existing}。

    existing 里的坏表达式会跳过，不影响给建议。
    """
    now = (now or clock.now()).replace(second=0, microsecond=0)
    valid: list[str] = []
    for expr in existing:
        text = str(expr or "").strip()
        if not text:
            continue
        try:
            # 校验语法，同时排除永远不命中的表达式。
            upcoming_cron_times(text, count=1, after=now)
        except ValueError:
            continue
        valid.append(text)

    if not valid:
        cron = "30 9 * * 1-5"
        return {
            "cron": cron,
            "reason": "现在没有其他定时任务；先给工作日 09:30 的默认，之后可以直接改。",
            "times": [t.isoformat(timespec="minutes")
                      for t in upcoming_cron_times(cron, count=5, after=now)],
            "existing": 0,
            "busy": [],
        }

    # 未来 7 天逐分钟采样；规则很少，页面点一次按钮的量级可以接受。
    start = now.replace(hour=0, minute=0) + timedelta(days=1)
    samples: list[datetime] = []
    per_hour = [0] * 24
    for day in range(7):
        base = start + timedelta(days=day)
        for minute in range(1440):
            dt = base + timedelta(minutes=minute)
            hit = False
            for expr in valid:
                if cron_matches(expr, dt):
                    hit = True
            if hit:
                samples.append(dt)
                per_hour[dt.hour] += 1

    # 候选：07:00–22:30，每半小时一个；用未来 7 天每天的同一时刻算冲突。
    # 30 分钟缓冲：现有任务常见是整点启动、跑一阵，擦边半小时也算高峰。
    best = None
    for hour in range(7, 23):
        for minute in (0, 30):
            conflicts = 0
            for day in range(7):
                cand = start + timedelta(days=day, hours=hour, minutes=minute)
                for s in samples:
                    if abs((s - cand).total_seconds()) <= 30 * 60:
                        conflicts += 1
            off_peak_penalty = 0 if 9 <= hour < 18 else (1 if 8 <= hour < 20 else 2)
            # 冲突优先，其次尽量工作时段，再其次整点/半点都行（30 分更不挤）
            score = (conflicts, off_peak_penalty, 0 if minute == 30 else 1, hour)
            if best is None or score < best[0]:
                best = (score, hour, minute, conflicts)

    assert best is not None
    _, hour, minute, conflicts = best
    cron = f"{minute} {hour} * * *"
    times = [t.isoformat(timespec="minutes")
             for t in upcoming_cron_times(cron, count=5, after=now)]
    busy = sorted(
        ({"hour": h, "count": c} for h, c in enumerate(per_hour) if c),
        key=lambda x: (-x["count"], x["hour"]),
    )
    peak = "、".join(f"{x['hour']:02d}:00" for x in busy[:2]) or "无"
    if conflicts == 0:
        reason = (f"现有 {len(valid)} 条定时任务，未来 7 天最集中的时段是 {peak}；"
                  f"建议每天 {hour:02d}:{minute:02d}，前后 30 分钟没有其他任务。")
    else:
        reason = (f"现有 {len(valid)} 条定时任务，未来 7 天最集中的时段是 {peak}；"
                  f"所有候选时段都有重叠，已选冲突最少的 {hour:02d}:{minute:02d}。")
    return {
        "cron": cron,
        "reason": reason,
        "times": times,
        "existing": len(valid),
        "busy": [{"hour": x["hour"], "count": x["count"]} for x in busy[:5]],
        "conflicts": conflicts,
    }


# ---------------------------------------------------------------------------
# 时段密度：不替用户选时间，只回答「这个 cron 接下来会撞上多少已有任务」。
# ---------------------------------------------------------------------------

def _existing_rules(existing, now: datetime) -> list[dict]:
    """把规则表达式或 {name, cron} 统一成可展示的规则清单。"""
    out: list[dict] = []
    for item in existing or []:
        if isinstance(item, dict):
            cron = str(item.get("cron") or "").strip()
            name = str(item.get("name") or "").strip()
        else:
            cron = str(item or "").strip()
            name = ""
        if not cron:
            continue
        try:
            upcoming_cron_times(cron, count=1, after=now)
        except ValueError:
            continue
        out.append({"name": name or "未命名任务", "cron": cron})
    return out


def inspect_cron(cron: str, existing, now: datetime | None = None) -> dict:
    """查看用户填的 cron 在接下来几次里，和已有定时任务有多挤。

    这不是“建议”，不返回替代表达式。调用方拿到统计后由用户自己决定是否换时间。
    """
    now = (now or clock.now()).replace(second=0, microsecond=0)
    expr = str(cron or "").strip()
    if not expr:
        raise ValueError("缺少 cron 表达式")
    try:
        upcoming_cron_times(expr, count=1, after=now)
    except ValueError as e:
        raise ValueError(str(e)) from e

    rules = _existing_rules(existing, now)
    times = upcoming_cron_times(expr, count=5, after=now)
    occurrences = []
    for at in times:
        exact, near = [], []
        for rule in rules:
            if cron_matches(rule["cron"], at):
                exact.append(rule["name"])
            hit = False
            for offset in range(-30, 31):
                probe = at + timedelta(minutes=offset)
                if cron_matches(rule["cron"], probe):
                    hit = True
                    break
            if hit:
                near.append(rule["name"])
        occurrences.append({
            "at": at.isoformat(timespec="minutes"),
            "exact": exact,
            "near": near,
            "exact_count": len(exact),
            "near_count": len(near),
        })

    exact_runs = sum(1 for x in occurrences if x["exact_count"])
    near_runs = sum(1 for x in occurrences if x["near_count"])
    busiest = max(occurrences, key=lambda x: (x["near_count"], x["exact_count"]),
                  default=None)
    if not rules:
        summary = ("现在还没有其他启用中的定时任务。这个表达式会按计划跑，"
                   "下面显示的是未来 5 次的执行时间。")
    elif not near_runs:
        summary = (f"未来 5 次里，这个时段前后 30 分钟没有其他定时任务；"
                   f"现有启用中的定时任务共 {len(rules)} 个。")
    else:
        summary = (f"未来 5 次里，{near_runs} 次前后 30 分钟已有任务"
                   + (f"，其中 {exact_runs} 次同一分钟也有任务" if exact_runs else "")
                   + f"。现有启用中的定时任务共 {len(rules)} 个。")
        if busiest:
            names = "、".join(busiest["near"][:4])
            at_text = str(busiest["at"])[5:16].replace("T", " ")
            summary += (f"最挤的是 {at_text}，有 {busiest['near_count']} 个任务"
                        + (f"（{names}）" if names else "") + "。")
    summary += "只按开始时间统计，不含每个任务实际跑多久。"
    return {
        "cron": expr,
        "existing": len(rules),
        "occurrences": occurrences,
        "exact_runs": exact_runs,
        "near_runs": near_runs,
        "busiest": busiest,
        "summary": summary,
    }
